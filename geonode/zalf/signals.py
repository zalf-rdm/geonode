"""Catalogue signal wiring for ZALF.

Two jobs:

1. Put maps into the catalogue at all. Upstream connects ``catalogue_post_save`` only
   for Dataset and Document (geonode/catalogue/models.py), so maps have never had their
   ``metadata_xml`` generated -- they carry the empty ``<gmd:MD_Metadata/>`` default.
   Exposing maps over CSW without this would publish empty records.

2. Keep the ISO scope code in sync in both places it lives: the ``csw_type`` column and
   the stored ISO XML. A map's record lists its member datasets, so the map has to be
   regenerated whenever one of its members changes, is unpublished, or is deleted.
"""

import logging

from django.db.models import signals

from geonode.catalogue.models import catalogue_post_save, catalogue_pre_delete
from geonode.base.models import LinkedResource, ResourceBase
from geonode.layers.models import Dataset
from geonode.documents.models import Document
from geonode.maps.models import Map
from geonode.zalf.catalogue import owning_series, preserves_custom_xml, regenerate_metadata, sync_csw_type
from geonode.zalf.xmlutils import to_compact_xml

logger = logging.getLogger(__name__)

# Carries a dataset's owning maps from pre_delete to post_delete. MapLayer.dataset is
# on_delete=SET_NULL, so by post_delete the link is already gone and the maps can no
# longer be looked up from the instance.
_PENDING_SERIES_ATTR = "_zalf_pending_owning_series"

# Snapshot of the fields a series record actually embeds about each member, taken in
# pre_save so post_save can tell whether a refresh is warranted at all.
_MEMBER_SNAPSHOT_ATTR = "_zalf_member_snapshot"


def _member_fingerprint(dataset):
    """The member attributes a series record actually embeds.

    The record carries member uuids only, and is_published decides whether a member is
    listed at all -- so nothing else can change what the series looks like.
    """
    return (getattr(dataset, "uuid", None), getattr(dataset, "is_published", None))


def sync_resource_csw_type(instance, sender, **kwargs):
    """Persist the ISO scope code of a saved resource into its csw_type column."""
    sync_csw_type(instance)


def snapshot_member(instance, sender, **kwargs):
    """Record what the series knows about this dataset, before the save lands."""
    if instance.pk is None:
        setattr(instance, _MEMBER_SNAPSHOT_ATTR, None)
        return

    previous = sender.objects.filter(pk=instance.pk).first()
    setattr(instance, _MEMBER_SNAPSHOT_ATTR, _member_fingerprint(previous) if previous else None)


def refresh_owning_series(instance, sender, **kwargs):
    """Regenerate the ISO XML of every map that aggregates this dataset.

    The series record lists its members (gmd:aggregationInfo), so a map's XML goes stale
    whenever a member's uuid changes or it is (un)published. The dependency runs
    member -> series, so the refresh has to run in that direction too.

    Only the embedded attributes are compared: a dataset save that changes none of them
    (a thumbnail, a bbox, a style) would otherwise cost a pycsw dispatch plus a full
    template render for every owning map.
    """
    snapshot = getattr(instance, _MEMBER_SNAPSHOT_ATTR, None)
    if snapshot is not None and snapshot == _member_fingerprint(instance):
        return

    regenerate_metadata(owning_series(instance))


def stash_owning_series(instance, sender, **kwargs):
    """Remember a dataset's maps before the MapLayer link is nulled out."""
    setattr(instance, _PENDING_SERIES_ATTR, list(owning_series(instance)))


def refresh_orphaned_series(instance, sender, **kwargs):
    """Drop a deleted dataset from the aggregationInfo of the maps that listed it."""
    stashed = getattr(instance, _PENDING_SERIES_ATTR, None)
    if stashed:
        regenerate_metadata(stashed)


def refresh_linked_series_map(instance, **kwargs):
    """Regenerate a map's ISO XML when a resource is (un)linked to or from it.

    ZALF extension: documents reach a map only through ``LinkedResource``, so without
    this a newly linked document would be absent from the map's ``gmd:aggregationInfo``
    until something else happened to re-render the record.
    """
    source = getattr(instance, "source", None)
    if source is not None and getattr(source, "resource_type", None) == "map":
        regenerate_metadata([source])


def compact_catalogue_xml(instance, sender, **kwargs):
    """Rewrite a freshly generated catalogue record in compact form.

    ZALF extension. Upstream's ``catalogue_post_save`` serialises with
    ``pretty_print=True``, which leaves whitespace-only text on ``gmd:code`` and friends;
    GDI-DE reads ``MD_Identifier/code`` directly and reports the result as an empty
    resource identifier. See ``geonode/zalf/xmlutils.py`` for the full explanation.

    Runs as its own ``post_save`` receiver so upstream's file stays untouched: the record
    is written once by upstream, then re-serialised here. Resources that preserve uploaded
    XML are skipped, matching ``sync_csw_type`` and the ``zalf_sync_csw_scope`` command:
    the document is the user's, not ours to rewrite. (Upstream stores those records as
    ``str(bytes)``, so they would not parse here anyway.)
    """
    if preserves_custom_xml(instance):
        return

    pk = instance.resourcebase_ptr_id if hasattr(instance, "resourcebase_ptr_id") else instance.pk
    if pk is None:
        return

    # Read the stored document rather than trusting ``instance``: upstream's
    # catalogue_post_save writes with a queryset ``update()``, which does not refresh the
    # instance, so ``instance.metadata_xml`` still holds the pre-save value here. The
    # receiver therefore has to look at what is actually in the database.
    stored = ResourceBase.objects.filter(pk=pk).values_list("metadata_xml", flat=True).first()
    if not stored:
        return

    compacted = to_compact_xml(stored)
    if compacted == stored:
        return

    # Queryset update rather than save(): this runs from post_save, and saving again would
    # recurse. Filtering on the value we just read makes the write conditional on the row
    # still holding that copy, so a concurrent regeneration is not overwritten.
    ResourceBase.objects.filter(pk=pk, metadata_xml=stored).update(metadata_xml=compacted)

    # Keep the in-memory copy consistent with the row: upstream wrote through a queryset
    # update too, so ``instance.metadata_xml`` is otherwise left holding an older document
    # for the rest of the request.
    instance.metadata_xml = compacted


def connect():
    """Connect the ZALF catalogue signals. Called from the AppConfig's setup hooks."""
    # Maps need the same catalogue treatment datasets and documents already get.
    signals.post_save.connect(catalogue_post_save, sender=Map, dispatch_uid="zalf_map_catalogue_post_save")
    signals.pre_delete.connect(catalogue_pre_delete, sender=Map, dispatch_uid="zalf_map_catalogue_pre_delete")

    # Keep csw_type (pycsw:Type / apiso:Type) aligned with the ISO scope code.
    for sender in (Dataset, Map):
        signals.post_save.connect(
            sync_resource_csw_type,
            sender=sender,
            dispatch_uid=f"zalf_sync_csw_type_{sender.__name__.lower()}",
        )

    # A series lists its members, so member changes invalidate the map's record.
    signals.pre_save.connect(snapshot_member, sender=Dataset, dispatch_uid="zalf_snapshot_member")
    signals.post_save.connect(refresh_owning_series, sender=Dataset, dispatch_uid="zalf_refresh_owning_series")
    signals.pre_delete.connect(stash_owning_series, sender=Dataset, dispatch_uid="zalf_stash_owning_series")
    signals.post_delete.connect(refresh_orphaned_series, sender=Dataset, dispatch_uid="zalf_refresh_orphaned_series")

    # Linked resources (documents in particular) are series members too.
    signals.post_save.connect(
        refresh_linked_series_map, sender=LinkedResource, dispatch_uid="zalf_refresh_linked_series"
    )
    signals.post_delete.connect(
        refresh_linked_series_map, sender=LinkedResource, dispatch_uid="zalf_refresh_linked_series_delete"
    )

    # Re-serialise every generated record compactly (see geonode/zalf/xmlutils.py). Runs
    # after upstream's catalogue_post_save, which writes the pretty-printed document.
    for sender in (Dataset, Map, Document):
        signals.post_save.connect(
            compact_catalogue_xml,
            sender=sender,
            dispatch_uid=f"zalf_compact_catalogue_xml_{sender.__name__.lower()}",
        )

    logger.debug("ZALF catalogue signals connected")
