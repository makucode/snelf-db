# Station index and third-party data

The offline station index in `snelf_db/stations-*.tsv` contains station names,
EVA numbers and DS100 codes from DB InfraGO **OpenStation**, derived from the
NeTEx export (snapshot 2026-11-23) through the station index in
[jorekai/db-timetable-mcp](https://github.com/jorekai/db-timetable-mcp).
Only the first three factual columns have been retained.

- Data source: [DB InfraGO OpenStation](https://www.bahnhof.de/daten/netex)
  (CC0; see [Marketplace](https://developers.deutschebahn.com/db-api-marketplace/apis/product/open-station)).
- Derived index: [stationIndex.ts](https://github.com/jorekai/db-timetable-mcp/blob/master/src/stations/stationIndex.ts).
  The source project is MIT-licensed; its notice follows.
- The live API is [OpenBoards](https://developers.deutschebahn.com/db-api-marketplace/apis/product/open-boards).
  No live response dumps, passenger data or credentials are bundled. The API's
  own terms and data attribution apply to live data.

## MIT notice for the derived station index

MIT License

Copyright (c) 2025-2026 Nils Jorek

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
