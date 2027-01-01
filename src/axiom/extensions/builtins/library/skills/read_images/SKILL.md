---
name: library.read_images
description: Read the pictures you filed before the library read images (or with an older reader): their words, a description where their label allows one, and their entities, so search finds them. A dry run lists them; apply reads them.
---

# library.read_images

Pictures filed before the library read images were stored and listed but were
not searchable. This finds the ones you filed whose current reading is from an
older image reader, or that have none, and lists them. Run it again with
`apply` and each is re-extracted with the installed image reader only (its
other extractions are kept): the words in it by OCR, a description from a
vision model when one is configured and the picture's label allows it, and the
entities in both.

A picture with no confirmed label, or labelled regulated or controlled, is
only read by OCR unless a vision model cleared for export-controlled content is
configured. Confirm a label first if you want a hosted model to describe it.

Risk: `reversible-write`. Only the pictures you filed are listed and read.

## Inputs

- `apply`: true to read them (default: list what would be read)
- `limit`: at most this many pictures (default 500)
