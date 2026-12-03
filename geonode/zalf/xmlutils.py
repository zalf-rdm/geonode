"""Serialise catalogue XML in the compact form GDI-DE and BonaRes expect.

Why this exists
---------------
``catalogue_post_save`` builds the ISO document with ``pretty_print=True``. That indents
every element, which leaves whitespace-only text on the parent of every child -- including
``gmd:code``::

    <gmd:identifier>
      <gmd:MD_Identifier>
        <gmd:code>
          <gco:CharacterString>…</gco:CharacterString>
        </gmd:code>

Here ``gmd:code.text`` is ``"\\n          "``. A consumer that reads ``MD_Identifier/code``
directly (rather than descending into ``gco:CharacterString``) therefore sees a node that is
non-empty but carries no identifier -- the GDI-DE test reports this as

    Es muss ein MD_Identifier/code-Element … vorhanden sein. Das Element darf nicht leer
    sein und muss den Ressourcenidentifikator als characterString enthalten.

The BonaRes reference records, which pass GDI-DE, are written compact, so ``code.text`` is
``None`` and the value lives only in ``gco:CharacterString``.

``lxml``'s ``remove_blank_text`` parser option is not enough on its own: it drops
whitespace *between* elements but keeps a whitespace-only leaf (verified against
lxml 6.x). Hence the explicit pass below.

This lives in ``geonode.zalf`` rather than patching upstream's
``geonode/catalogue/models.py``, so upstream merges stay clean.
"""

import logging

from lxml import etree

logger = logging.getLogger(__name__)


def _drop_whitespace_text(element):
    """Remove whitespace-only ``text``/``tail`` values from ``element`` and its children.

    Only whitespace-only nodes are touched. Mixed content (an element that already had real
    text plus child elements) is left alone, so this cannot silently drop data.
    """
    if element.text is not None and not element.text.strip():
        element.text = None
    if element.tail is not None and not element.tail.strip():
        element.tail = None

    for child in element:
        _drop_whitespace_text(child)


def to_compact_xml(xml):
    """Return ``xml`` re-serialised compactly, without indentation or blank text nodes.

    Args:
        xml: a serialised XML string or bytes, or an lxml element.

    Returns:
        str: the document without pretty-printing, or the input unchanged if it cannot be
        parsed. A record that fails to parse here is a bug worth seeing in the logs, not a
        reason to break the catalogue save that triggered us.
    """
    if isinstance(xml, (str, bytes)):
        try:
            root = etree.fromstring(xml, parser=etree.XMLParser(remove_blank_text=True))
        except (etree.XMLSyntaxError, ValueError):
            # ValueError: lxml refuses a *str* that carries an encoding declaration. That
            # is reachable -- an uploaded document keeps its ``<?xml ... encoding=...?>``
            # header when the catalogue backend was unreachable and catalogue_post_save
            # returned without rewriting the record. A receiver must never fail the save
            # that triggered it, so log and leave the document alone.
            logger.warning("to_compact_xml: could not parse catalogue XML, leaving it as-is", exc_info=True)
            return xml
    else:
        root = xml

    _drop_whitespace_text(root)
    return etree.tostring(root, encoding="unicode")
