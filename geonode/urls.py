#########################################################################
#
# Copyright (C) 2018 OSGeo
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#
#########################################################################

import django
from django.urls import path
from django.conf.urls import include
from django.urls import re_path
from django.conf import settings
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.conf.urls.static import static
from geonode.sitemap import DatasetSitemap, MapSitemap
from django.views.generic import RedirectView, TemplateView
from django.contrib import admin
from django.conf.urls.i18n import i18n_patterns
from django.views.i18n import JavaScriptCatalog
from django.contrib.sitemaps.views import sitemap

import geonode.proxy.urls
from geonode.upload.api.views import ImporterViewSet, ResourceImporter
from . import views
from . import version

from geonode.api.urls import api, router
from geonode.api.views import verify_token, user_info, roles, users, admin_role

from geonode import geoserver
from geonode.utils import check_ogc_backend
from geonode.base import register_url_event
from geonode.zalf.views import SocialAccountClaimView, imprint as zalf_imprint, llms_txt, robots_txt
from .people.views import CustomSignupView, CustomLoginView
from oauth2_provider.urls import app_name as oauth2_app_name, base_urlpatterns, oidc_urlpatterns

admin.autodiscover()

js_info_dict = {"domain": "djangojs", "packages": "geonode"}

sitemaps = {"dataset": DatasetSitemap, "map": MapSitemap}

# homepage = register_url_event()(TemplateView.as_view(template_name="index.html"))
homepage = register_url_event()(TemplateView.as_view(template_name="zalf/index.html"))

urlpatterns = [
    re_path(r"^$", homepage, name="home"),
    re_path(r"^help/$", TemplateView.as_view(template_name="help.html"), name="help"),
    # Extra Pages
    re_path(r"^about/$", TemplateView.as_view(template_name="about.html"), name="about"),
    re_path(r"^faq/$", TemplateView.as_view(template_name="zalf/faq.html"), name="faq"),
    # Static route on purpose: repository_sso redirects account_login straight to
    # Keycloak, so the ORCID explanation cannot live on the allauth login page.
    re_path(
        r"^what_is_orcid/$",
        TemplateView.as_view(template_name="zalf/what_is_orcid.html"),
        name="what_is_orcid",
    ),
    re_path(r"^upload/$", TemplateView.as_view(template_name="upload.html"), name="upload"),
    # Temporary submission page (#867). Not under /upload/: the ingress routes that
    # prefix to the separate Upload Tool deployment, so Django never sees it.
    re_path(
        r"^submit_data/$",
        TemplateView.as_view(template_name="submit_data.html"),
        name="submit_data",
    ),
    re_path(r"^publications/$", TemplateView.as_view(template_name="publications.html"), name="publications"),
    re_path(r"^data_policy/$", TemplateView.as_view(template_name="data_policy.html"), name="data_policy"),
    re_path(r"^how_to_cite/$", TemplateView.as_view(template_name="how_to_cite.html"), name="how_to_cite"),
    # The imprint is not maintained here: it forwards to ZALF's, which is the
    # authoritative one for the operating institution and is kept current by
    # them (#731). Redirecting at the URL rather than repointing each link means
    # every existing reference -- both footers, the cookie notice, bookmarks,
    # anything already published -- ends up in the right place from this one
    # definition. The view lives in geonode.zalf so this upstream file keeps
    # only the route.
    re_path(r"^imprint/$", zalf_imprint, name="imprint"),
    re_path(r"^privacy/$", TemplateView.as_view(template_name="privacy.html"), name="privacy"),
    re_path(r"^privacy_cookies/$", TemplateView.as_view(template_name="privacy-cookies.html"), name="privacy-cookies"),
    # Meta
    re_path(r"^sitemap\.xml$", sitemap, {"sitemaps": sitemaps}, name="sitemap"),
    re_path(r"^robots\.txt$", robots_txt, name="robots"),
    re_path(r"^llms\.txt$", llms_txt, name="llms"),
    # The issue and some tools spell it llm.txt; keep that spelling working.
    re_path(r"^llm\.txt$", RedirectView.as_view(pattern_name="llms", permanent=True)),
    re_path(r"(.*version\.txt)$", version.version, name="version"),
]

urlpatterns += [
    # ResourceBase views
    re_path(r"^base/", include("geonode.base.urls")),
    re_path(r"^resources/", include("geonode.base.base_urls")),
    # Dataset views
    re_path(r"^datasets/", include("geonode.layers.urls")),
    # Remote Services views
    re_path(r"^services/", include("geonode.services.urls")),
    # Map views
    re_path(r"^maps/", include("geonode.maps.urls")),
    # Documents views
    re_path(r"^documents/", include("geonode.documents.urls")),
    # Apps views
    re_path(r"^apps/", include("geonode.geoapps.urls")),
    # Catalogue views
    re_path(r"^catalogue/", include("geonode.catalogue.urls")),
    # Group Profiles views
    re_path(r"^groups/", include("geonode.groups.urls")),
    # Harvesting views
    re_path(r"^harvesters/", include("geonode.harvesting.urls")),
    # ident
    re_path(r"^ident.json$", views.ident_json, name="ident_json"),
    # h keywords
    re_path(r"^h_keywords_api$", views.h_keywords, name="h_keywords_api"),
    # Social views
    re_path(r"^account/signup/", CustomSignupView.as_view(), name="account_signup"),
    re_path(r"^account/login/", CustomLoginView.as_view(), name="account_login"),
    # ZALF: account-claim page (issue #954); keep this before the allauth include.
    re_path(r"^account/claim/$", SocialAccountClaimView.as_view(), name="socialaccount_claim"),
    re_path(r"^account/", include("allauth.urls")),
    re_path(r"^invitations/", include("geonode.invitations.urls", namespace="geonode.invitations")),
    re_path(r"^people/", include("geonode.people.urls")),
    re_path(r"^api/v2/users/", include("geonode.people.api.urls")),
    re_path(r"^avatar/", include("avatar.urls")),
    re_path(r"^activity/", include("actstream.urls")),
    re_path(r"^announcements/", include("announcements.urls")),
    re_path(r"^social/", include("geonode.social.urls")),
    re_path(r"^security/", include("geonode.security.urls")),
    # Accounts
    re_path(r"^account/ajax_lookup$", geonode.views.ajax_lookup, name="account_ajax_lookup"),
    re_path(
        r"^account/moderation_sent/(?P<inactive_user>[^/]*)$",
        geonode.views.moderator_contacted,
        name="moderator_contacted",
    ),
    re_path(
        r"^account/moderation_needed/",
        geonode.views.moderator_needed,
        name="moderator_needed",
    ),
    # OAuth2/OIDC Provider
    re_path(r"^o/", include((base_urlpatterns + oidc_urlpatterns, oauth2_app_name), namespace="oauth2_provider")),
    re_path(r"^api/o/v4/tokeninfo", verify_token, name="tokeninfo"),
    re_path(r"^api/o/v4/userinfo", user_info, name="userinfo"),
    # Api Views
    re_path(r"^api/roles", roles, name="roles"),
    re_path(r"^api/adminRole", admin_role, name="adminRole"),
    re_path(r"^api/users", users, name="users"),
    re_path(
        r"api/v2/resources/(?P<pk>\w+)/copy",
        ResourceImporter.as_view({"put": "copy"}),
        name="importer_resource_copy",
    ),
    re_path(r"^api/v2/", include(router.urls)),
    re_path(r"^api/v2/", include("geonode.api.urls")),
    re_path(r"^api/v2/", include("geonode.management_commands_http.urls")),
    re_path(r"^api/v2/api-auth/", include("rest_framework.urls", namespace="geonode_rest_framework")),
    re_path(r"^api/v2/", include("geonode.facets.urls")),
    re_path(r"^api/v2/", include("geonode.assets.urls")),
    # metadata views
    re_path(r"^api/v2/", include("geonode.metadata.api.urls")),
    re_path(r"", include(api.urls)),
    re_path(
        r"uploads/upload",
        ImporterViewSet.as_view({"post": "create"}),
        name="importer_upload",
    ),
]

# Local AJAX login is only available when local (non-social) login is allowed
if not getattr(settings, "SOCIALACCOUNT_ONLY", False):
    urlpatterns += [
        re_path(r"^account/ajax_login$", geonode.views.ajax_login, name="account_ajax_login"),
    ]

# django-select2 Widgets
if "django_select2" in settings.INSTALLED_APPS:
    urlpatterns += [
        path("select2/", include("django_select2.urls")),
    ]

urlpatterns += i18n_patterns(
    re_path(r"^admin/", admin.site.urls, name="admin"),
)

# Internationalization Javascript
urlpatterns += [
    re_path(r"^i18n/", include(django.conf.urls.i18n), name="i18n"),
    re_path(r"^jsi18n/$", JavaScriptCatalog.as_view(), js_info_dict, name="javascript-catalog"),
]

urlpatterns += [  # '',
    re_path(r"^showmetadata/", include("geonode.catalogue.metadataxsl.urls")),
]

if check_ogc_backend(geoserver.BACKEND_PACKAGE):
    from geonode.geoserver.views import get_capabilities

    # GeoServer Helper Views
    urlpatterns += [  # '',
        # Upload views
        re_path(r"^upload/", include("geonode.upload.urls")),
        # capabilities - DEPRECATED: these urls and views will be removed in future versions of GeoNode
        re_path(r"^capabilities/layer/(?P<layerid>\d+)/$", get_capabilities, name="capabilities_dataset"),
        re_path(r"^capabilities/map/(?P<mapid>\d+)/$", get_capabilities, name="capabilities_map"),
        re_path(r"^capabilities/user/(?P<user>[\w.@+-]+)/$", get_capabilities, name="capabilities_user"),
        re_path(r"^capabilities/category/(?P<category>\w+)/$", get_capabilities, name="capabilities_category"),
        re_path(r"^gs/", include("geonode.geoserver.urls")),
    ]

if settings.NOTIFICATIONS_MODULE in settings.INSTALLED_APPS:
    notifications_urls = f"{settings.NOTIFICATIONS_MODULE}.urls"
    urlpatterns += [  # '',
        re_path(r"^notifications/", include(notifications_urls)),
    ]
if "djmp" in settings.INSTALLED_APPS:
    urlpatterns += [  # '',
        re_path(r"^djmp/", include("djmp.urls")),
    ]

# Set up proxy
urlpatterns += geonode.proxy.urls.urlpatterns

# Serve static files
urlpatterns += staticfiles_urlpatterns()
urlpatterns += static(settings.LOCAL_MEDIA_URL, document_root=settings.MEDIA_ROOT)

# Internationalization Javascript
urlpatterns += [
    re_path(r"^metadata_update_redirect$", views.metadata_update_redirect, name="metadata_update_redirect"),
]

handler500 = "geonode.views.err500"

if settings.KEYCLOAK_SSO_ENABLED:
    from repository_sso import oidc as central_oidc

    urlpatterns = [
        re_path(r"^", include("repository_sso.urls")),
        re_path(r"^account/oidc/(?P<provider_id>[^/]+)/login/$", central_oidc.login, name="openid_connect_login"),
        re_path(
            r"^account/oidc/(?P<provider_id>[^/]+)/login/callback/$",
            central_oidc.callback,
            name="openid_connect_callback",
        ),
    ] + urlpatterns
