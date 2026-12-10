# Signal Peak 2.2.2 Release Notes

This patch restores OpenStreetMap Standard tiles in the desktop maps after OSM blocked requests made with the generic TkinterMapView user agent.

- Identify the app as Signal Peak in map tile requests.
- Stop preloading tiles outside the visible map.
- Save tiles in a persistent local cache, honor server expiry, and revalidate expired tiles when supported.
- Limit simultaneous tile requests to four.

Install the new Windows executable from the `Signal-Peak-Windows-2.2.2` build artifact. Existing `ViewshedData` can remain in place. Topo tiles use a separate provider; the same request and cache behavior now applies to both map styles.
