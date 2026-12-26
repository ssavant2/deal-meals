# Known Issues & Limitations

Store-specific limitations and known quirks that are unlikely to be fixed.

## Coop

### Physical stores: No product links
Physical store offers on Coop don't have clickable product links in their HTML.
E-commerce product URLs (via EAN) don't resolve either ("Kategorin kunde inte hittas").
Physical store offers will show without link buttons in the recipe popup.

### Offer scraping: undocumented APIs
Coop has no public, documented API for offers. The app uses the same APIs as
coop.se, which can change without notice. E-commerce offers fall back to reading
the web page in a browser if the API stops working. Physical stores have no
fallback.

### Physical stores: slow price lookup
Ordinary prices for physical stores are looked up one product at a time in
Coop's product search, with pauses to avoid overloading it. A large store can
take several minutes. E-commerce offers already include ordinary prices.


## Willys and Hemköp

### E-commerce: long fetches
A promotion can cover many varieties of a product, and most of them are hidden
behind the promotion. The app looks them up one promotion at a time, with pauses.
Willys takes a few minutes and Hemköp eight to nine. Physical stores only publish
one row per promotion, so varieties cannot be listed there.

## Recipe sources

### A full fetch may keep old recipes
A full fetch replaces a source's recipes and removes the ones it no longer finds.
If the site refuses requests, or many pages or a recipe list cannot be read, the
app saves what it got and removes nothing. The page then says that some recipes
could not be fetched. Run the full fetch again later to clear out old recipes.

## Arla

### Only a few new recipes per run
Arla.se blocks automated reading after a couple of pages. The app stops when that
happens, keeps the recipes it already has and continues with other pages in the
next run. A full fetch that is stopped is reported as failed and deletes nothing.

## Matching

### Compound ingredient alternatives ("eller")
Some recipes list alternatives as a single ingredient line, e.g.:
- "Pasta, ris eller potatis och sallad samt ev. lite färsk timjan"
- "pasta, ris eller potatis"

These get extracted as a combined keyword group (`pasta / ris / potatis / timjan / sallad`)
that matches products across all alternatives. The alternatives are grouped together
and sorted by discount, so the best deal is shown first. The offer count for the
ingredient may appear high since it includes all alternatives.

## Scheduling

### One schedule per scraper
Each recipe source and store can only have one schedule. This is enforced by the
database with a unique scraper/store id. To change a schedule, update the
existing one — creating a new one for the same source replaces the old one.

## Security

### No built-in authentication
Deal Meals does not include login or user accounts. Anyone who can reach the app
can use it.

For the full threat model, accepted tradeoffs, and recommended deployment
boundaries, see [SECURITY.md](SECURITY.md).

## General

### One scrape at a time
Only one store scrape can run at a time. Recipe scraper runs are tracked
separately, and the UI prevents starting the same recipe scraper twice. Store
scrapes are serialized because they replace the active offer set and can involve
heavy Playwright/browser work.

### Synchronous database layer
The database layer uses synchronous SQLAlchemy, which blocks the async event loop
during queries. This is fine for a single-user LAN app but would need migration
to async SQLAlchemy if the app were ever scaled to many concurrent users.
