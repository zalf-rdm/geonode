from django.conf import settings
from django.contrib import messages
from django.core.mail import send_mail
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.cache import never_cache

from geonode.base.models import ResourceBase
from geonode.utils import resolve_object
from geonode.zalf.models import ClaimRequest, HighlightedCase, TrainingResource
from geonode.zalf.api.cms_utils import render_markdown

# The site's other languages (fr, es, it) fall back to the English setting:
# the operator publishes an imprint in German and English only. The German text
# remains the legally authoritative one.
IMPRINT_FALLBACK_LANGUAGE = "en"


def zalf_imprint_url(language=None):
    """
    The configured imprint URL for `language`, falling back to English.

    Read from settings on each call rather than captured at import: that keeps
    `override_settings` working in tests, and lets a deployment change the URL
    without the module having been imported at the right moment.
    """
    code = (language or translation.get_language() or IMPRINT_FALLBACK_LANGUAGE).split("-")[0].lower()
    urls = {
        "de": settings.ZALF_IMPRINT_URL_DE,
        "en": settings.ZALF_IMPRINT_URL_EN,
    }
    return urls.get(code) or urls[IMPRINT_FALLBACK_LANGUAGE]


def imprint(request):
    """
    Forward /imprint/ to the operator's imprint in the reader's language.

    Resolved per request rather than with a static RedirectView because the
    target depends on the active language, which LocaleMiddleware sets from the
    session, cookie or Accept-Language.

    Temporary (302) on purpose, for two reasons: a 301 is cached hard by
    browsers, so restoring a local imprint later would pin anyone who visited
    once to zalf.de; and a cached permanent redirect would also freeze the
    language chosen on the first visit.
    """
    return redirect(zalf_imprint_url(), permanent=False)


def landing_page_url(resource):
    """
    URL of the ZALF landing page of a resource. Uses the same type segments as the
    landing routes of the client (#/landing/<map|tabular-collection|dataset|document>/<pk>);
    tabular datasets are datasets. Other types have no landing page and keep their own page.
    """
    # resource_type can be empty for resources not created through the resource manager
    polymorphic_ctype = getattr(resource, "polymorphic_ctype", None)
    resource_type = resource.resource_type or (polymorphic_ctype.model if polymorphic_ctype else None)
    if resource_type == "map":
        segment = "tabular-collection" if resource.subtype == "tabular-collection" else "map"
    elif resource_type in ("dataset", "document"):
        segment = resource_type
    else:
        return resource.get_absolute_url()
    return f"/catalogue/#/landing/{segment}/{resource.pk}"


def resolve_landing_uuid(request, uuid):
    """
    /landing/<uuid>/ -> the landing page of the resource.

    Stable target for DOIs (zalf-rdm/geonode#823): GeoNode's /catalogue/uuid/<uuid>
    redirects to the viewer (for a data collection: the map), not to the landing page.
    Same permission check as /catalogue/uuid/<uuid>.
    """
    resource = resolve_object(request, ResourceBase, {"uuid": uuid})
    return redirect(landing_page_url(resource))


def case_detail(request, slug):
    obj = get_object_or_404(HighlightedCase, slug=slug, is_active=True)
    return render(
        request,
        "zalf/cms_detail.html",
        {
            "page_title": obj.localized("title"),
            "image_url": obj.image.url if obj.image else None,
            "body_html": render_markdown(obj.localized("body_markdown")),
            "back_href": "/",
            "back_label": _("Back to home"),
        },
    )


def training_detail(request, slug):
    obj = get_object_or_404(TrainingResource, slug=slug, is_active=True)
    return render(
        request,
        "zalf/cms_detail.html",
        {
            "page_title": obj.localized("title"),
            "page_subtitle": obj.organizer,
            "image_url": obj.thumbnail.url if obj.thumbnail else None,
            "body_html": render_markdown(obj.localized("body_markdown")),
            "back_href": "/trainings/",
            "back_label": _("Back to trainings"),
        },
    )


def trainings_list(request):
    """
    The training overview is only published while there is content (#850).

    With no active training resources the page is a bare shell — a heading over an
    empty grid — so it is hidden rather than shown empty. Adding resources in the
    CMS publishes it again; no code change is needed for that. `training_detail`
    already 404s for missing or inactive resources.
    """
    if not TrainingResource.objects.filter(is_active=True).exists():
        raise Http404("No active training resources.")
    return render(request, "zalf/trainings.html")


def cms_index(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())
    return render(request, "zalf/cms.html")


def robots_txt(request):
    """
    Serve /robots.txt as text/plain (#752).

    Replaces the upstream TemplateView, which rendered the same template as
    text/html and had no deployment switch. `ZALF_ROBOTS_ALLOW_INDEXING` is read
    per request, so `override_settings` works in tests and a deployment can keep
    a staging instance out of search engines without a code change. The policy
    behind the template is documented in zalf_docs/robots_and_llms_txt.md.
    """
    content = render_to_string(
        "robots.txt",
        {
            # getattr matches the documented defaults, so a deployment with a
            # settings module that does not define the keys still gets a
            # robots.txt instead of a 500. Without SITEURL the links are
            # relative, which is still valid robots.txt.
            "site_url": getattr(settings, "SITEURL", "").rstrip("/"),
            "allow_indexing": getattr(settings, "ZALF_ROBOTS_ALLOW_INDEXING", True),
        },
    )
    return HttpResponse(content, content_type="text/plain; charset=utf-8")


def llms_txt(request):
    """
    Serve /llms.txt, the site summary for AI agents (#752).

    The format follows https://llmstxt.org/: a title, a one-line summary, then
    links to the catalogue, sitemap, data policy and API. Rendered from a
    template with absolute URLs from SITEURL, so a deployment serves its own
    hostnames without editing the file.
    """
    content = render_to_string(
        "llms.txt",
        {
            # Same fallbacks as robots_txt: no SITEURL yields relative links,
            # and the repository address is the documented contact default.
            "site_url": getattr(settings, "SITEURL", "").rstrip("/"),
            "contact_email": getattr(settings, "THEME_ACCOUNT_CONTACT_EMAIL", "repository@zalf.de"),
        },
    )
    return HttpResponse(content, content_type="text/plain; charset=utf-8")


@method_decorator(never_cache, name="dispatch")
class SocialAccountClaimView(View):
    """Explain an account conflict and let the user request a manual link."""

    template_name = "zalf/account_claim.html"

    def _context(self, request, **extra):
        return {
            "claim": request.session.get("social_claim"),
            "contact_email": settings.SOCIALACCOUNT_CLAIM_CONTACT_EMAIL,
            "submitted": False,
            **extra,
        }

    def get(self, request):
        return render(request, self.template_name, self._context(request))

    def post(self, request):
        claim = request.session.get("social_claim")
        if not claim:
            return render(request, self.template_name, self._context(request))

        if not claim.get("subject"):
            messages.error(request, _("The login session is incomplete. Please start the login again."))
            return render(request, self.template_name, self._context(request))

        claim_request, created = ClaimRequest.objects.get_or_create(
            provider=claim.get("provider", "ORCID"),
            subject=claim.get("subject", ""),
            defaults={
                "email": claim.get("email", ""),
                "orcid": claim.get("orcid", ""),
                "full_name": claim.get("full_name", ""),
                "first_name": claim.get("first_name", ""),
                "last_name": claim.get("last_name", ""),
                "message": request.POST.get("message", "").strip(),
            },
        )

        if created:
            try:
                send_mail(
                    subject=f"GeoNode account claim {claim_request.reference}",
                    message=(
                        "A user requested to link their Keycloak/ORCID identity to an existing "
                        "GeoNode profile.\n\n"
                        f"Reference: {claim_request.reference}\n"
                        f"Provider: {claim_request.provider}\n"
                        f"Keycloak subject: {claim_request.subject}\n"
                        f"ORCID iD: {claim_request.orcid or '-'}\n"
                        f"Authenticated email: {claim_request.email or '-'}\n"
                        f"Name: {claim_request.full_name or '-'}\n"
                        f"Message: {claim_request.message or '-'}\n\n"
                        f"Review: {request.build_absolute_uri(reverse('admin:zalf_claimrequest_change', args=[claim_request.pk]))}\n"
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[settings.SOCIALACCOUNT_CLAIM_CONTACT_EMAIL],
                    fail_silently=True,
                )
            except Exception:
                pass

        request.session.pop("social_claim", None)
        return render(
            request,
            self.template_name,
            self._context(
                request,
                submitted=True,
                reference=claim_request.reference,
                reused=not created,
                status=claim_request.get_status_display(),
            ),
        )
