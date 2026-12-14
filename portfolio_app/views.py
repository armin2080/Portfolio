import logging
from datetime import timedelta

from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.core.mail import send_mail
from django.conf import settings
from django.db import connection
from django.db.models import Count, Prefetch
from django.db.models.functions import TruncDate
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import render, redirect
from django.utils import timezone
from django_ratelimit.decorators import ratelimit

from . import resume_latex
from .models import (
    Category,
    Certificate,
    ContactMessage,
    Education,
    PageView,
    Profile,
    Project,
    Skill,
    WorkExperience,
)
from .forms import ContactForm, ResumeOptionsForm
from .utils import client_ip

logger = logging.getLogger(__name__)


def published_skills():
    """Prefetch a project's skills, leaving out any that are not published.

    A hidden skill must not appear on a project card, and filtering in the
    prefetch keeps this to one query rather than one per card. `parent` is
    selected because the card rolls a tag up to its main skill
    (see ``Project.display_skills``).
    """
    return Prefetch(
        'skills_used',
        queryset=Skill.objects.filter(is_published=True).select_related('parent'),
    )


def index(req):
    skills = Skill.objects.filter(is_published=True, parent__isnull=True)[:3]
    # select_related/prefetch_related avoid extra queries in the card markup.
    projects = (
        Project.objects.filter(is_published=True)
        .select_related('category')
        .prefetch_related(published_skills())[:3]
    )
    profile = Profile.objects.first()

    return render(req, 'homepage.html', {
        'skills': skills,
        'projects': projects,
        'profile': profile,
    })


def healthz(req):
    """Liveness probe for an external uptime monitor.

    Checks the two things a visitor actually depends on: the database and the
    cache (which backs rate limiting and the generated CV). The LaTeX engine is
    reported too, but its absence does not fail the probe — the site is fully
    browsable without it, only the CV download is unavailable.

    Deliberately cheap and side-effect free apart from one short-lived cache
    key, so a monitor polling every few minutes costs nothing. It is excluded
    from the visitor statistics and from robots.txt.
    """
    checks = {}
    healthy = True

    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        checks['database'] = 'ok'
    except Exception:
        logger.exception('Health check: database is unavailable')
        checks['database'] = 'error'
        healthy = False

    try:
        cache.set('portfolio:healthz', 'ok', 10)
        if cache.get('portfolio:healthz') != 'ok':
            raise RuntimeError('cache write was not readable')
        checks['cache'] = 'ok'
    except Exception:
        logger.exception('Health check: cache is unavailable')
        checks['cache'] = 'error'
        healthy = False

    checks['latex'] = 'ok' if resume_latex.engine_available() else 'unavailable'

    response = JsonResponse(
        {'status': 'ok' if healthy else 'error', 'checks': checks},
        status=200 if healthy else 503,
    )
    response['Cache-Control'] = 'no-store'
    response['X-Robots-Tag'] = 'noindex'
    return response


@ratelimit(key='ip', rate='3/h', method='POST', block=False)
def contact_view(req):
    was_limited = getattr(req, 'limited', False)

    if req.method == 'POST':
        # Rate limit check
        if was_limited:
            return render(req, 'contact.html', {
                'form': ContactForm(),
                'rate_limited': True,
            })

        # Honeypot check — if filled, silently pretend success
        if req.POST.get('url', '') != '':
            return redirect('contact_success')

        form = ContactForm(req.POST)
        if form.is_valid():
            name = form.cleaned_data['name']
            email = form.cleaned_data['email']
            message = form.cleaned_data['message']

            # Save before emailing so a mail failure never loses the message.
            ContactMessage.objects.create(
                name=name,
                email=email,
                message=message,
                ip_address=client_ip(req),
            )

            try:
                send_mail(
                    subject=f'Portfolio: New message from {name}',
                    message=f"New message from: {name} ({email})\n\n{message}",
                    from_email=settings.EMAIL_HOST_USER,
                    recipient_list=['arminmaddah.a@gmail.com'],
                )
            except Exception:
                # The message is already stored and visible in /admin/.
                logger.exception("Failed to send contact form email from %s", email)

            # POST-redirect-GET so a refresh does not resend the message
            return redirect('contact_success')
    else:
        form = ContactForm()

    return render(req, 'contact.html', {'form': form})


def contact_success(req):
    return render(req, 'success.html')


@ratelimit(key='ip', rate='5/m', method='POST', block=False)
def admin_login_view(req):
    """The admin login, with a brute-force limit in front of it.

    Django does not throttle failed admin logins itself. This site is behind
    Cloudflare, but the origin should not depend on that for the one page that
    guards every edit, so the login gets a per-IP limit too. ``AdminSite.login``
    is reused as-is, including its ``?next=`` handling.
    """
    if getattr(req, 'limited', False):
        return HttpResponse(
            'Too many login attempts. Please wait a minute and try again.',
            status=429,
            content_type='text/plain',
        )

    from django.contrib import admin

    return admin.site.login(req)


def privacy_view(req):
    """Privacy notice. Required because the site stores contact-form data and
    records anonymous visitor statistics (GDPR Art. 13)."""
    return render(req, 'privacy.html', {
        'retention_days': settings.ANALYTICS_RETENTION_DAYS,
    })


@staff_member_required
def dashboard(req):
    """Private visitor statistics. Only signed-in staff can open this."""
    days = 30
    now = timezone.now()
    since = now - timedelta(days=days)

    humans = PageView.objects.filter(is_bot=False)
    recent = humans.filter(viewed_at__gte=since)

    today = timezone.localdate()

    # Daily series, including days with no traffic so the chart has no gaps.
    counts = {
        row['day']: row['views']
        for row in recent.annotate(day=TruncDate('viewed_at'))
        .values('day')
        .annotate(views=Count('id'))
    }
    chart = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        chart.append({'day': day, 'views': counts.get(day, 0)})

    peak = max((point['views'] for point in chart), default=0) or 1
    for point in chart:
        # Rounded up so a non-zero day always draws a visible bar.
        point['percent'] = max(2, round(point['views'] / peak * 100)) if point['views'] else 0

    def top(field, limit=8):
        """Most frequent values for one column, ignoring blanks."""
        return list(
            recent.exclude(**{field: ''})
            .values(field)
            .annotate(views=Count('id'))
            .order_by('-views')[:limit]
        )

    context = {
        'window_days': days,
        'views_today': humans.filter(viewed_at__date=today).count(),
        'views_window': recent.count(),
        'views_total': humans.count(),
        'unique_today': humans.filter(viewed_at__date=today)
        .exclude(visitor_hash='')
        .values('visitor_hash')
        .distinct()
        .count(),
        'unique_window': recent.exclude(visitor_hash='')
        .values('visitor_hash')
        .distinct()
        .count(),
        'bot_views': PageView.objects.filter(is_bot=True).count(),
        'chart': chart,
        'top_pages': top('path'),
        'top_countries': top('country'),
        'devices': top('device_type', limit=5),
        'browsers': top('browser', limit=5),
        'operating_systems': top('os', limit=5),
        'referrers': top('referrer', limit=8),
        'messages_count': ContactMessage.objects.count(),
        'retention_days': settings.ANALYTICS_RETENTION_DAYS,
        'analytics_enabled': settings.ANALYTICS_ENABLED,
    }
    return render(req, 'dashboard.html', context)


def skills_view(req):
    """Main skills as cards, each listing its sub-skills."""
    main_skills = list(
        Skill.objects.filter(is_published=True, parent__isnull=True)
        .order_by('display_order', 'start_date', 'name')
    )
    published_subskills = list(
        Skill.objects.filter(is_published=True, parent__isnull=False)
        .order_by('display_order', 'start_date', 'name')
    )

    # One query for every tag, then dedupe in Python so a project counts once
    # per main skill even when it carries several of that skill's sub-skills.
    tags = {}
    for project_id, skill_id in Project.skills_used.through.objects.values_list(
        'project_id', 'skill_id'
    ):
        tags.setdefault(skill_id, set()).add(project_id)

    subskills_by_parent = {}
    for subskill in published_subskills:
        subskills_by_parent.setdefault(subskill.parent_id, []).append(subskill)

    cards = []
    for skill in main_skills:
        children = subskills_by_parent.get(skill.pk, [])
        project_ids = set(tags.get(skill.pk, set()))
        for child in children:
            project_ids |= tags.get(child.pk, set())
        cards.append({
            'skill': skill,
            'subskills': children,
            'project_count': len(project_ids),
        })

    return render(req, 'skills.html', {
        'cards': cards,
        # Kept for the older flat template and any tests that expect it.
        'skills': [card['skill'] for card in cards],
    })


def projects_view(req):
    category_slug = req.GET.get('category', '')
    projects = (
        Project.objects.filter(is_published=True)
        .select_related('category')
        .prefetch_related(published_skills())
    )
    categories = Category.objects.all()

    if category_slug:
        projects = projects.filter(category__slug=category_slug)

    return render(req, 'projects.html', {
        'projects': projects,
        'categories': categories,
        'active_category': category_slug,
    })


def resume_view(req):
    profile = Profile.objects.first()
    educations = Education.objects.all()
    work_experiences = WorkExperience.objects.all()
    # Main skills only: the resume lists the headline skills, not the whole tree.
    skills = Skill.objects.filter(is_published=True, parent__isnull=True)
    certificates = Certificate.objects.all()

    # The download is offered when there is something to serve: an uploaded CV,
    # or failing that a machine that can build one. Presenting a button that
    # returns an error is worse than not presenting it.
    has_stored_cv = _stored_cv(profile) is not None

    return render(req, 'resume.html', {
        'profile': profile,
        'educations': educations,
        'experiences': work_experiences,
        'skills': skills,
        'certificates': certificates,
        'can_generate_cv': has_stored_cv or resume_latex.engine_available(),
        # Which of the two the button will do, so the page can describe it
        # honestly ("the CV below" vs "tailored from this page").
        'cv_is_uploaded': has_stored_cv,
    })


@ratelimit(key='ip', rate='5/h', method='POST', block=False)
def resume_generator_view(req):
    """Choose what goes into the CV, then download it.

    The page opens on the same selection the plain download button uses, so the
    default is the recommended CV rather than an empty form this way round: the
    visitor changes what they want to differ from the recommendation.

    Submitting renders and compiles the chosen combination and returns it as a
    download. Nothing is stored — the cache key is the content, so a combination
    asked for before is served straight from the cache.

    The POST is rate limited because every *new* combination is a full LaTeX
    compile, which is ~20s on the production server and holds the site's only worker.
    The selections decide the cache key, so varying them is the one way to ask
    for fresh work each time. The limit is deliberately strict (five an hour):
    it is abuse mitigation for a personal site, and a visitor tailoring one CV
    needs a handful of tries, not thirty. A global hourly ceiling on compiles in
    ``resume_latex`` backs this up if the requests come from many addresses.
    """
    was_limited = getattr(req, 'limited', False)

    if req.method == 'POST':
        form = ResumeOptionsForm(req.POST)
        if not was_limited and form.is_valid():
            try:
                compilation = resume_latex.generate_pdf(form.to_options())
            except resume_latex.ResumeError:
                logger.exception('Could not generate the CV')
                return render(req, 'resume_unavailable.html', status=503)

            response = HttpResponse(compilation.pdf, content_type='application/pdf')
            response['Content-Disposition'] = resume_latex.content_disposition()
            # Regenerated content is keyed by a hash, so a short private cache is
            # safe; the browser must not serve one selection for another.
            response['Cache-Control'] = 'private, no-cache'
            return response
    else:
        form = ResumeOptionsForm(initial=resume_latex.default_selection())

    caps = resume_latex.budget_caps()
    sections = [
        {'name': name, 'label': label, 'field': field, 'cap': caps[name]}
        for name, label, field in form.sections()
    ]
    return render(req, 'resume_generator.html', {
        'form': form,
        # Each selectable section with its bound field and its cap, so the page
        # can state the cap. A selection that exceeds one is trimmed to the most
        # relevant items; that should be visible rather than a surprise.
        'sections': sections,
        'rate_limited': was_limited,
    })


def _stored_cv(profile):
    """The uploaded CV file to serve, or None.

    ``Profile.resume_en`` is the CV a visitor downloads. ``storage.exists`` is
    checked rather than just the field: the database can name a file that was
    removed from disk (a restore that missed ``media/``, or a prune), and a
    download button that 500s is worse than one that falls back.
    """
    if profile is None or not profile.resume_en:
        return None
    field = profile.resume_en
    if not field.storage.exists(field.name):
        logger.warning('Profile.resume_en names a missing file: %s', field.name)
        return None
    return field


@ratelimit(key='ip', rate='10/h', method='GET', block=False)
def resume_download_view(req):
    """Send the CV as a PDF download.

    The CV is an **uploaded file** (``Profile.resume_en``), not something built
    per request. Serving it is a file read, which matters on the production
    server: the generated CV used to cost a ~20s LaTeX compile the first time
    after any content change, holding the site's only worker. A written CV also
    lets the layout be tuned for an ATS, which a document rendered from database
    fields cannot be.

    If no file is uploaded, this falls back to generating one from the site's
    content (see portfolio_app/resume_latex.py), so the button still works on a
    fresh installation or if the upload is ever removed. That fallback is what
    the rate limit protects: a stored file is just a read.
    """
    profile = Profile.objects.first()
    stored = _stored_cv(profile)

    if stored is not None:
        # FileResponse streams it, so the size is irrelevant here even though the
        # current file is small.
        response = FileResponse(stored.open('rb'), content_type='application/pdf')
        response['Content-Disposition'] = resume_latex.content_disposition()
        # The URL is stable while the content is not, so a short private window
        # is the right compromise: a replaced CV appears within minutes without
        # re-downloading the file on every visit.
        response['Cache-Control'] = 'private, max-age=300'
        return response

    if getattr(req, 'limited', False):
        return HttpResponse(
            'Too many downloads. Please try again in a few minutes.',
            status=429,
            content_type='text/plain',
        )

    try:
        compilation = resume_latex.generate_pdf()
    except resume_latex.ResumeError:
        # Missing engine, a compile that timed out, or a document that no longer
        # compiles. All are our problem, not the visitor's, and all are more
        # useful as a short apology than as a stack trace.
        logger.exception('Could not generate the CV')
        return render(req, 'resume_unavailable.html', status=503)

    response = HttpResponse(compilation.pdf, content_type='application/pdf')
    response['Content-Disposition'] = resume_latex.content_disposition()
    # Regenerated content is keyed by a hash, so a short private cache is safe.
    response['Cache-Control'] = 'private, max-age=300'
    return response
