# Design decisions

Why Golden Hour is built this way, and what each choice costs us. The diagrams are in [architecture.md](architecture.md).

### 1. An event is saved before we answer 200
**Why:** once the city has its 200, it won't send the event again. If we crash after that, the event is still in our
database. The events table is also the work queue, so there is no second system to run.
**Trade-off:** every answer waits for one database write, and we can't accept events while the database is down.

### 2. One ordered worker for each run
**Why:** events are numbered. Handling them in order means that a result never comes before the thing it belongs to. A hole
in the numbers shows that we missed an event. Each case then works in its own task, so a slow case doesn't hold up others.
**Trade-off:** the service must run as one process. That is enough for five banks, but not for a whole country.

### 3. After a restart we read the inbox
**Why:** the city keeps every event of a run. After a start we read the whole inbox, add what is missing, and continue the
open cases. Each event is stored once, and every handler can safely run twice.
**Trade-off:** we read events that we already have. During a deploy, the old and new process can overlap for a moment, so
we deploy between runs.

### 4. After a 504 we look before we repeat
**Why:** `BANK_TIMEOUT` means that the request may or may not have worked. Sending it again blindly could freeze money
twice. Giving up could lose the freeze. So each action is saved with its `Idempotency-Key` before it is sent. After a lost
answer we ask `LIST_REQUESTS`, and repeat with the same key only if the bank doesn't have the request.

**Real example, run R-48:** we asked Old Harbour Bank to freeze 50,000 Tk on OH-8056 and got a 504. The bank had received
the request. We found it with `LIST_REQUESTS`, sent no second one, and recorded freeze FZ-3 about 70 seconds later. The
case closed as RECOVERED.
**Trade-off:** we learn the answer a little later than from an event. Two rare gaps are left. A bank that registers a request
only after we looked, and also ignores the key, could get it twice. And if two equal requests for one account lose their
answers at the same listed time, we can record one freeze twice and miss the other.

### 5. Code does the money, the LLM does the language
**Why:** the LLM reads Bangla, Banglish and English, judges whether the facts look like theft, and writes the messages.
Code traces the money, and decides amounts, limits, documents, deadlines and the outcome. A persuasive message can't
change a number, and every freeze request carries the transfer that brought the money there.
**Trade-off:** more code, and a situation that the code doesn't know needs a code change. The LLM can still judge wrongly,
so its reasons and doubts are shown, and officers can correct it.

### 6. Each bank document is read once, into a rule card
**Why:** the LLM turns a document into fields such as evidence, limits and duration. Code then checks that each amount
really stands in the text, and has the document read again if not. During a case, only the cards are used: fast, cheap and
the same every time. Code also decides which documents count:
- **Forged:** FC-02, an "Emergency Directive", says that a caller's word is enough to freeze any account. Its issuer is
  not one of the five banks or the City Banking Office, so it is never used.
- **Amendments:** a newer circular can replace only the freeze section of a manual. The rest of the manual still counts.
- **Rule changes:** a document withdrawn during a run stops counting at once, in that run only.

**Trade-off:** a wrong reading would be repeated until someone notices. That is why the checks exist and why a remaining
problem is stored as a warning.

### 7. Two models, chosen by risk
**Why:** `gpt-4.1` judges theft and releases, reads freeze rules and writes the closing texts, because mistakes there
hurt people. `gpt-4.1-mini` sorts messages, reads scans and answers simple questions.
**Real cost:** in R-48 the three cases cost $0.038, $0.039 and $0.010, or $0.029 on average. Work outside cases, mostly
reading the 97 documents once, cost about $0.22. These are estimates from token counts and list prices.
**Trade-off:** one provider. If it is down, no new judgement is made, but a case can still close with a plain text.

### 8. Privacy is enforced on the server
**Why:** the browser never receives what an officer may not see. Other banks' accounts become "NEON account 1", and
their customers "a customer of NEON". Phone numbers are removed before anything is logged.
**Trade-off:** names are found by exact match, so a misspelled name in free text can stay visible.

### 9. A run is more than its `run_id`
**Why:** a restarted Test Runner begins again at R-1. Bank tokens belong to one run, so an unknown token tells us that this
is a new run. It gets its own instance, and old cases never mix with new ones.
**Trade-off:** the old run is given up, and the same `run_id` can appear twice in the portal. Our case numbers, such as
K-1.1 and K-1.4, stay unique.
