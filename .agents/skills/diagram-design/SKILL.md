---
name: diagram-design
description: 'Draft a self-contained HTML and SVG technical diagram for software architecture, network flows, databases, or technical documentation.'
license: MIT
metadata:
  version: '1.0.0'
---

# Diagram design

## Scope and inputs

Use this skill when a reviewer needs a portable technical diagram. Read the
supplied specification and produce a reviewable HTML draft. Ask for or infer
the audience, the entities and relationships in scope, the reading direction,
and the largest and smallest expected display sizes. Mark uncertain topology
and cardinality explicitly.

## Layout and visual hierarchy

1. Choose one reading direction. Group related nodes in labeled boundaries
   and align them to a grid. Reserve space for edge labels and arrows.
2. Use concise node labels. Show direction with arrowheads, relationship
   meaning with labels, and database cardinality at the relevant endpoints.
   Label trust, process, and storage boundaries only when they matter.
3. Use consistent box geometry, stroke weights, and spacing. Emphasize the
   main flow with a single restrained accent. Use dashed lines or a label
   for secondary relationships. Avoid gradients, glows, and decorative icons.
4. Use an inline SVG with a `viewBox`, responsive dimensions, and system fonts.
   Give labels room at the smallest intended width. Allow horizontal scrolling
   for dense diagrams. Use `<tspan>` for intentional line breaks.
5. Add a `<title>` and `<desc>` with unique IDs linked through
   `aria-labelledby` on the SVG. Include a short text summary of the
   relationships in the HTML. Convey meaning with text or line styles as well
   as color.

## Theme

Define CSS variables in the document and override them in a
`prefers-color-scheme: dark` media query.

| Role | Light | Dark |
| --- | --- | --- |
| Canvas | `#F8FAFC` | `#0F172A` |
| Node surface | `#FFFFFF` | `#1E293B` |
| Text | `#0F172A` | `#F1F5F9` |
| Border and connector | `#475569` | `#94A3B8` |
| Primary accent | `#1D4ED8` | `#93C5FD` |

## Scope and verification

- Use embedded CSS and inline SVG. Exclude JavaScript, CDNs, frameworks,
  external fonts, remote assets, and event handlers. Escape supplied labels
  before inserting them into HTML or SVG.
- Use generic architecture labels and placeholders. Omit private data,
  internal hostnames, network addresses, and credentials.
- Deliver a single `.html` draft with a short verification record. Open it
  offline, check both themes and the smallest intended width, and confirm
  that labels, connectors, and arrowheads remain visible and unambiguous.
  Record any checks that remain pending.
