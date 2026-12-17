# Annotation guideline: activities of a company website (WZ 2025)

You annotate what a company **does** according to its website, as a
statistical office would classify it under WZ 2025 (= NACE Rev. 2.1). The
list of codes (Unterklassen) is `catalog.tsv`: code, title, `umfasst`
(includes), `umfasst_nicht` (excludes, with "siehe XX.XX.X" pointers).

## What counts as an activity

WZ distinguishes three kinds of activity of one unit:

1. **Main activity (Haupttätigkeit).** What the company mostly earns its
   money with. Exactly one, listed first.
2. **Secondary activities (Nebentätigkeiten).** Further goods or services
   the company offers **to third parties** as a line of business of its
   own: something a customer can buy or commission on its own. Code each
   one, also when it lies in a completely different section. Examples:
   - a car dealer: retail of cars 47.81.1 + repair 95.31.3 + car wash
     95.31.2;
   - a joinery that also runs a funeral service: 16.23/43.32 + 96.30.1;
   - a tax adviser who also offers business consulting: 69.20 + 70.20.0;
   - a goldsmith making, selling and repairing jewellery.
3. **Ancillary activities (Hilfstätigkeiten).** They only serve the company's
   own main activity, and WZ never codes them separately:
   - transport or delivery of its own goods (a restaurant delivering its
     own meals is still a restaurant);
   - its own administration, IT, marketing, warehousing;
   - a manufacturer selling its own products (that is part of
     manufacturing);
   - a club's or school's offers to its own members or pupils: youth
     group, lessons, trips, a clubhouse bar for members.

## Rules that decide most cases

- **One trade = one activity.** The services a trade lists are not separate
  activities: a heating installer doing heating, sanitary, ventilation and
  bathroom renovation; a Hochbau firm doing masonry; a joiner doing glazing;
  a landscaper doing paving. They become separate only when the site
  presents them as a separate business, e.g. its own name, page or
  department offered to outside customers.
- **A shop is coded by its main product range (Hauptsortiment).** Do not
  code one retail code per product group. A second retail code only for a
  clearly separate second shop or business, e.g. a petrol station shop next
  to a car dealer.
- **Retail, wholesale, manufacturing and repair are always different
  codes**, also for the same product. Wholesale is selling to businesses
  (Gastronomie, Handel, Gewerbe, minimum order quantities); retail is selling
  to consumers (shop, opening hours, online shop for private customers).
- **Associations.** An association or chamber is coded as itself (94.11 /
  94.12 / 94.99.x), not by its members' trade. A sports club is 93.12.0.
  A music or culture club: read the catalog (94.99.2 lists clubs for music,
  culture, hobbies).
- **Agency vs. own business.** Brokering for others is the brokerage code:
  real estate agents, insurance agents, travel agencies.
- **Read the `umfasst_nicht` notes** of the code you pick. If the excluded
  case is exactly what the company does, follow the "siehe" pointer.
- **No business on the page** (domain for sale, bot check, error page,
  encyclopedia article, private hobby page) → an empty list.

## Rules settled by the arbiters (2026-10-12)

1. **Sub-services of a trade are one code.** They are separate only when
   the site presents them as a business of its own: own page, tile, brand
   or crew.
2. **One shop, one retail code** for its main range. The firm's own
   manufacturing (e.g. a sewing atelier) or repair is a separate code.
3. **An integrated upstream stage is not a secondary activity** when its
   product is not sold to third parties: own vineyard for own wine, own
   slaughtering for own butcher's shop.
4. **Training offered by an association or chamber.** A named,
   fee-charging academy open beyond members is coded separately:
   - 85.59.2 for qualifications for a role (licensed coaches, club
     managers);
   - 85.59.9 otherwise;
   - 85.40.3 only for formal career-advancement qualifications.

   Members-only offers and one-line mentions are not coded.
5. **Neighbouring codes are decided by the catalog's notes** (`umfasst`,
   `umfasst_nicht`), not by the titles.
6. **The main activity is what the text says the firm mainly does and
   invests in,** not what its name or META claims.
7. **What is not the firm's own business is not coded:** a course whose
   fee goes to someone else, a venue that only hosts, a notice to
   customers.
8. **The same evidence gets the same treatment.** If one bare menu item
   counts as a business, comparable menu items count too.
9. **Under the 5-activity limit, explicit text beats inference.**
10. **A facility's own page** (one Kita, one home, one branch of a larger
    operator): code what this page presents as offered, not the operator's
    other branches mentioned in passing.
11. **Age groups of a Kita.** The Krippe is folded into the Kita (85.10.2)
    unless it is a separate unit with its own building. A Hort (88.91.1) is
    a separate code.
12. **Services of an association beyond training.** A fee-charging
    service open to the public gets its own code, e.g. a consumer centre's
    paid advice, 88.99.3. Funded projects that are the association's
    purpose stay in its 94.99 code.
13. **A multi-service welfare organisation.** The mission statement is not
    an activity. The main activity is the service the text describes most;
    mark the confidence low when nothing tells.
14. **A product shown under the firm's own name is coded as shown,** e.g.
    an insurer's funeral insurance, unless the site says another company
    provides it.

## Output

One JSON object per line, in the file named in your task:

```json
{"site": 121, "activities": [
  {"activity": "<short German name>", "code": "<NN.NN.N>",
   "evidence": "<short verbatim quote from the site text>", "main": true}],
 "confidence": "hoch|mittel|niedrig", "note": "<optional short sentence>"}
```

- Main activity first.
- At most 5 activities.
- Every evidence quote must appear word for word in the site file.
- Every code must exist in `catalog.tsv`.
- Use `KEINER` only if no code fits at all.
