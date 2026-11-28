# kansei discovers every board that answers, and the candidate filter decides what shows

Users alone can't find boards fast enough to fill kansei, so kansei also **Discovers** them: it takes board tokens from Common Crawl's URL index and puts every board that answers on kansei, with nobody reviewing it. Likewise, a board a user looks up goes on kansei whether or not they follow it. Whether a board has anything to show is left to the **Candidate** filter on each ingest, so a company with no Japan roles today is already on kansei, and can be followed, when it opens one.

We considered having discovery propose only boards with Japan candidates, for the owner to approve in bulk. That needs a proposed state, a rejected state, a review command and a re-check cycle for boards that were empty when probed. Putting every board on kansei needs none of them: a board kansei removed is never discovered again, so removal already does what rejection would.

## Consequences

- With thousands of foreign boards, a posting that says only "Remote" would flood the candidates, so remote now counts only when it is open to Japan.
- The ingest caps its concurrent requests and reads boards with no listed candidates and no followers once a day, so that thousands of quiet boards don't hit the ATSs every hour.
- A board that fails every read for 7 days is gone, since crawls remember boards that have closed. It isn't removed: a board that was down for a week can come back.
- Search shows a partial company match only when the board has listed candidates, since most boards have none.
