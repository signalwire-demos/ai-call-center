# Features

What this AI Call Center does.

This is a reference implementation built on **SignalWire's Programmable Unified Communications** platform. It replaces the traditional CCaaS stack (Twilio Flex + TaskRouter, Five9, Genesys, etc.) with a single runtime where AI agents and human agents share the same infrastructure, the same call state, and the same tools.

---

## Overview

- **AI-first call handling.** Inbound callers reach an AI receptionist that gathers name, preferred language, and intent, then routes to a specialist (AI or human) with full context carried forward.
- **Hybrid routing.** Four queue strategies (FIFO, Round-Robin, Priority-Based, Skill-Based) with per-queue SLA thresholds, automatic callback enrollment when waits exceed the cap, and language-matched agent preference.
- **One runtime for everything.** Calls are stateful objects on SignalWire's control plane: no external state machines, no middleware reassembly, no separate "AI provider" and "telephony provider."
- **Browser-based agent desktop.** WebRTC softphone, real-time transcription, live event stream, and in-call controls, in a dark-themed React UI designed for dense operator use.

---

## Call handling & routing

### Inbound flow

1. A SignalWire phone number receives a call.
2. The number routes to an SWML webhook handler that returns the receptionist AI agent's SWML document.
3. The AI receptionist greets the caller, asks for their name and language (English, Spanish or French), and calls a `set_caller_language` tool silently to persist it. A returning caller with a stored preferred language is greeted in that language without being asked. See "Multilingual support" below for the limits.
4. The receptionist matches the caller's need to one of the workspace's configured departments (the seeded floor has sales, support and billing; admins add more) and offers a choice between an AI specialist or a human agent. **Where the caller goes is decided in code from the caller's own words, not from which transfer tool the model calls** (`_connect_caller`): an option they name in answer to the choice decides; an answer that names neither ("yeah", "sure") gets one yes/no question ("Say yes for a person, or no for our automated assistant"), and a second unclear answer goes to the assistant, which can still escalate; a request for a person made earlier in the call counts when the model quotes it and the transcript confirms it, including when the caller's later answer can't be read (a caller who asked for a person is never sent to the assistant because one reply came through garbled), and a caller who already asked isn't asked again. "I'll wait" and Spanish/French agreement ("está bien, espero", "claro", "d'accord") answer the yes/no question, and the choice is recognised as asked in whichever language the receptionist put it (a question naming both a person and the assistant), so a Spanish caller's answer to it is read instead of being asked again. An AI specialist that serves another department's queue (billing's AI is the support specialist by default) escalates to that department, not its own.
5. Depending on the choice:
   - **AI specialist**: transferred with preserved context to the department's agent: Sales AI or Support AI for those two, and for any other queue the **generic specialist**, which configures itself for that team per call (see "Agent roster").
   - **Human**: transferred into a queue and connected to an available agent in a multi-party conference (see "Conference-based bridging").

### Phone number management

- List and route every phone number on the SignalWire account from an admin tab.
- Per-number routing to the call center's entry-point webhook with one click.
- Backend uses the documented `call_handler='relay_script'` + `call_relay_script_url` pair, which creates a proper **SWML Webhook** Fabric resource rather than a cXML Webhook.
- URLs rotate automatically when the ngrok tunnel rotates in dev (see "Infrastructure").

### Queue routing

Four strategies, selectable per queue:

| Strategy | Behavior |
|---|---|
| **FIFO** | Earliest-idle agent wins |
| **Round-Robin** | Cycles through eligible agents |
| **Priority-Based** | Call priority weighs into selection |
| **Skill-Based** | Routes to the agent with the highest configured skill level for that queue |

Every strategy runs **after** a language-preference pass: the router first narrows to agents whose language profile matches the caller's preferred language, then applies the selected strategy. If no language match exists, the router falls back to the full available pool and flags the call for live translation on conference join.

Additional per-queue knobs:

- **SLA threshold**: time the caller can wait before the queue is considered at risk.
- **Max wait cap, then callback enrollment**: once the caller has waited this long for a person, they are auto-enrolled in the callback queue, hear an announcement, and the call ends. The wait is every queue stay summed (entering the queue until answered or leaving it): time with the AI receptionist and time talking to an agent don't count, and a re-queue doesn't reset it. The queue view's "Time in queue" and callback countdown run on the same clock. (The config field is named `max_wait_before_ai_fallback`, but it does not hand the caller to an AI agent. See `queue_dispatch._claim_hold_release`.)
- **Default priority**: where a new caller starts in this queue's line (1 is served first). The AI moves a caller two places for an urgency it heard (something down or broken now, a billing error, distress: ahead; a general question: behind) and tells the agent why; a VIP contact goes one place ahead.
- **AI agent route**: which AI specialist takes callers who choose the assistant. Blank means the generic specialist, so a queue created in the UI works end to end without any code.
- **Per-agent skill levels**: 0 to 10, used by skill-based routing.

### Waiting, offers and hangups

How a queued call moves, and how the system notices a caller who has gone (SignalWire sends no call-state webhook for an inbound call answered by SWML, so each phase uses the events it does produce):

- **Callers hold until an agent answers.** A waiting caller is in the SWML hold cycle: position announcements, music, the cap. The music is a segment of waiting in SignalWire's own queue (`enter_queue`, with our music as its `wait_url`), for the queue's leave event; who gets the caller is still our routing, since nothing ever connects to that queue. Being offered to an agent doesn't move them; the agent's **Answer** does (`calling.transfer` into the call's conference), so a caller is never left alone in a conference an agent might not answer.
- **Offers ring for 25 seconds.** Unanswered, the call goes back to its queue and the agent goes on Break (they're evidently away). Declined, it goes back to the queue. The banner comes down in every tab the agent has open when the call is answered, declined, missed or ends.
- **Only an offer hands a caller to an agent.** Going Available, over the socket or `PUT /api/queues/agent/status`, makes the agent routable and dispatch offers them the next caller; nothing takes a caller off a queue without that claim and the Answer that moves them. There is no pull path that pops the head caller without both. End is `POST /api/calls/<id>/end`, which hangs up the caller.
- **A caller who hangs up is noticed within seconds.** On hold (and while an offer rings), SignalWire's queue reports `leave` the moment they hang up; in a conversation, their own conference leave does. A leave is also what a move looks like (a hold segment running out, an Answer, a transfer), and the leg then fetches its next document within a second or two, so a leave with no fetch for 8 s is a hangup and closes the call: dequeued, the ringing banner withdrawn. A hangup during an announcement (the greeting, a position announcement), which plays outside the queue, is reported by the live transcription the queue runs on the caller's line: what it sends after the call ends carries the call's end time (about 14 s later), and a caller still holding or being offered is closed. Last of all, a holding caller who stops fetching for 75 s has hung up, and is closed before they can be offered to anyone (an Answer on them says "The caller hung up").
- **An agent's dropped line doesn't hang up the caller.** If the agent's leg drops mid-call (a crash, a reload, the network), the caller hears an apology and goes back to the front of the queue. **End** hangs the caller up. A reload or a closed tab during a call asks first ("Leave site?"); if the page goes, it tells the server as it unloads, and the caller is back in the queue within about 2 s instead of waiting out SignalWire's ~60 s media timeout in silence (a crash, which sends nothing, still takes the timeout).
- **A caller who hangs up on the AI is noticed too, the moment it happens.** Every agent registers the AI's reserved hangup hook; SignalWire calls it when an AI session ends, with whether the caller's line is still up. A session that ended because the caller hung up closes the call, even mid-handoff; a handoff, where the line is still up, is left alone.
- **The watchdog** closes anything left over (age caps per state, measured from when the call entered it) and hangs up the leg of whatever it closes.

### Direct-to-queue skip

Phone numbers can bypass the AI triage entirely and land callers directly in a specific queue's routing flow. Useful for published VIP lines or department-specific direct dials.

### Callback queue

Agent-facing callback management for callers who'd rather not wait:

- **Callers can ask for one.** Tell the receptionist "call me back tomorrow at three" and it books the callback, says the time and time zone back, and moves it if you want another. The same goes for a callback that reaches someone at a bad time. The date is worked out in code from the workspace's time zone (Settings > Call Handling), up to a week ahead.
- Scheduled callbacks wait under **Scheduled**, then move to **Pending** with a notice to agents when they come due. An agent dials them; nothing dials on its own. Calling early takes a deliberate "Call as soon as possible" first.
- Schedule a callback for a contact (agent-initiated or programmatic via API), or change its time from the callback's detail pane.
- Pending callbacks are a shared pool: agents claim one, release it back, or dial it with one click.
- Outcome tracking per attempt (success, no-answer, etc.) with real-time Socket.IO updates to everyone watching the pool.
- Callback dials run answering-machine detection: voicemail gets a short message, not a stranded AI pitch.

The caller-initiated IVR path ("press 1 for a callback and keep your place in line") is planned but not yet wired.

### Conference-based bridging

Human agents join calls via **Call Fabric conferences**, not direct phone-to-phone bridges. This means:

- The caller and agent are both members of the same conference room.
- Agents can be added or removed without disturbing the caller.
- Multi-agent flows (backup, supervisor join, takeover) all use the conference as the stable anchor.
- Audio operations (mute, deaf, play) work at the member level.

**The transport decision.** A two-leg *bridge* (SWML `connect`, SignalWire's native `enter_queue`) is the simpler shape; a *conference* gives multi-party (supervisor monitor, whisper, barge, takeover, bring-in-a-colleague) and is what call centers conventionally do. Every call uses a conference, because the multi-party features are the demo. (There is no keypad: SignalWire's REST call commands can't send DTMF digits.) There is no per-queue bridge transport either: with the native queue deciding which caller an agent gets, a bridge ignores the hold cap and the language-fallback policy, never takes callers out of the product's own queue, and loses track of a caller who hangs up while waiting. The `call_transport` package keeps the seam a second transport would plug into.

---

## AI agents & knowledge

### Agent roster

Six AI agents ship out of the box, all defined in Python with the SignalWire Agents SDK:

| Agent | Route | Role |
|---|---|---|
| **Receptionist** | `/receptionist` | Triage entry point: name, language, intent, routing. One persona ("Sam") across every department |
| **Sales AI Specialist** | `/sales-ai` | Product questions, qualifying, demo offers. RAG-enabled, live catalog in the prompt |
| **Support AI Specialist** | `/support-ai` | Troubleshooting, account help. RAG-enabled |
| **Generic AI Specialist** | `/specialist` | Any other queue. Learns its team per call from the queue row (name, description) and escalates to the same queue. Knowledge base and external tools come from the bindings assigned to "AI Specialist (any team)" in Settings, which every such queue shares; per-queue overrides (an assignment under `<slug>-ai`) are honoured when present but there is no UI for them yet. This is what makes "create a queue in Settings" a complete feature |
| **Outbound Sales Agent** | `/outbound-sales` | Proactive outbound sales follow-up |
| **Outbound Support Agent** | `/outbound-support` | Outbound support check-ins |

The routing tools resolve the department list from the call's workspace at execution time, so a queue created while the service is running is routable on the next call.

### Multilingual support

What works, and the one thing that does not:

- The **receptionist** speaks English, Spanish and French (STT, TTS and LLM all language-native) and asks the caller's language in its greeting. The **AI specialists** speak the same three: a caller handed to one carries on in the language they were speaking with the receptionist (it opens in it, from the language recorded on the call). Their fillers ("one moment", "let me check on that") are written in each of the three languages, since the platform says a filler word for word rather than through the model. Their lookups run in English whatever the caller speaks: the knowledge base's embedding model (`all-MiniLM-L6-v2`) and the shop's product matching are English-only, so the specialist translates the question ("¿tienen garantía?" becomes "warranty"), and a search the model leaves in Spanish or French that misses is sent back to be asked again in English; a multilingual embedding model would lift that, at the cost of re-indexing.
- A **returning caller** with a stored `preferred_language` is greeted in that language on their next call, with a one-phrase offer of English (see "Language memory" below). This is the path that works for a first-time non-English caller *after* their first call.
- Caller language is stored on the call record, flows with the call through transfers, and drives the language-matched routing and Live Translate below.
- **The limit:** there is no ASR language auto-detect on the platform. A first-time caller who opens in Spanish is transcribed by the English recognizer until the model has enough to switch on; "persona por favor" can arrive as "persona for Favor". The agent does switch once it can read the request, and the language gate fires once per call. Until per-call ASR language selection or auto-detect exists, the reliable demo of the multilingual chain is a known Spanish-speaking caller, or a caller who answers the language question.

### Knowledge base (RAG)

- Per-agent document collections backed by PostgreSQL + **pgvector**.
- **Seeded out of the box**: the sales and support collections ship with example documents (product specs, comparisons, policies, troubleshooting guides) for the same fictional shop the bundled DemoShop MCP gateway sells, so the specialists can answer real questions on the first call. First boot embeds them automatically; no manual reindex step. Replace them with your own content in Settings > Knowledge Base; the seed runs once and never overwrites or restores what you change.
- Deliberately no prices in the seeded documents: what we sell, what it costs and what's in stock come from the live catalog tool, so the documents can't go stale against it.
- Upload documents via the admin UI; trigger reindex to regenerate embeddings.
- A collection of up to 20,000 characters (the seeded ones are about 15,000) rides in its AI agents' prompts whole, so an answer never depends on the model choosing to look something up. A larger one gives the specialist the passages matching the caller's stated reason, and the agent searches for the rest with a SWAIG function (`search_knowledge`).
- Assignments are dynamic: reindex a collection and agents pick up new content within minutes, no restart needed.
- The human-agent **Factbook** search (manual, from-transcript, auto, and Assist lookups) derives its collection from the call's queue (the queue's AI agent route, then that route's collection assignment), so a support call searches the support KB, not a hardcoded default.

### Context preservation

- Caller name, intent, language, and any additional data collected by one agent are passed through to the next via SWML `global_data`.
- Context survives AI-to-AI transfers (receptionist to sales AI), AI-to-human transfers (hands off to agent with full background), and human-to-AI handoffs (agent can re-hand a call back to an AI specialist).
- When a human agent picks up a transferred call, a **pre-join TTS whisper** speaks the collected context into their ear *before* they enter the conference, so they walk in knowing who's on the other end and why.
- **Returning-caller memory.** Inbound calls resolve the caller's contact server-side and inject a tiered memory block into the AI (`/internal/call-context` into `global_data`, plus a "Known Caller" prompt section): known callers are greeted by confirmation ("Am I speaking with Fred?") instead of interrogation, and after they confirm, the AI may offer the last call's topic once (recent, non-spam topics only). Caller ID is treated as a hint, never verification; `Contact.notes`/`custom_fields` are excluded from the payload on purpose.
- **AI-only calls learn.** The post-prompt lifts confirmed name/company/language onto the Contact with the same no-clobber rules as queue transfers (shared `contact_enrichment` service), so an AI-resolved call updates durable customer identity. AI prose never touches `Contact.notes` (human-curated).
- **Callback dials open with context.** A dialed callback re-injects the snapshotted context (name, reason, callback flag) so the AI opens by *returning* the call about the stated reason rather than asking who they are.
- **Escalations carry the specialist's work.** `escalate_to_human` captures a current `work_summary` (steps tried, results, next step) at transfer time; it renders in the AgentContextCard and pre-join whisper, so callers don't have to repeat themselves to the human.
- **Multi-agent summaries compose.** Each AI session's assessment is kept under `ai_context.session_summaries`; prose summary/notes append labeled sections instead of first-write-wins, and the latest AI disposition wins unless a human saved one. Contact call counts increment once per call (creation-site only) and reconcile from truth at call end.
- **Interaction digest.** Every contact carries a rolling, token-bounded digest of their last 3 terminal calls (reason, outcome, one-line summary), regenerated at call end. It feeds the AI's Known Caller context and the agent desktop's ring-time banner ("Returning · last: vacuum suction · 2d ago"), and is built to serve a future chat channel from the same source.
- **Language memory.** `Contact.preferred_language` is a durable, human-settable language for a caller (the AI seeds it from a call while empty and never overwrites a human's value). On a later call the agent **opens in that language** (the per-request language list is reordered so the right voice speaks first), then offers English in one short phrase, because a phone number is not a person: if the caller answers in English the AI switches immediately and re-stamps the call's language. Applies only when the documented language is non-English *and* one the agent actually speaks; anything else opens in English. A migration fills it from existing call history, so callers who already told us once benefit on their next call.
- **Caller-history search.** AI specialists on calls with an identified returning caller get a `search_caller_history` tool over a per-workspace pgvector index of past-call summaries, hard-filtered server-side to that contact. For "I called months ago about..." moments the digest can't hold; the AI is instructed to search before making the caller re-explain.

### Mid-call AI message injection

Admins viewing an active AI call can send a system message that's injected into the AI's prompt context mid-conversation, to steer the AI without interrupting the caller.

### Sentiment reporting

The AI agents have a silent `report_sentiment` tool and call it when they notice the caller's tone shift (score, reason, timestamp). It is the model's judgment, not a measurement: a call where the AI never calls the tool shows no sentiment. What it does report appears on the agent/supervisor UI and is kept with the call.

---

## Agent desktop

### Online presence

Agents toggle between Available / Busy / After-Call / Break / Offline. The Call Fabric SDK initializes on Available; queue routing only considers agents in the Available state.

When a call ends, the agent drops into After-Call automatically with a **60-second ACW countdown** shown in the status pill, which returns them to Available at zero. Manually selecting After-Call is deliberate and never expires.

The status is the account's, not the tab's: every change, by the agent, by dispatch or by a call's end, shows in all of the agent's tabs and on the supervisors' screens. While an agent is offered a call or talking on one, no tab can put them back in the pool. Choosing Break or Offline during an offer turns the offer down, so the call goes to someone else. While they're talking, they can't change their status until the call ends. Only the first tab to answer an offer joins the call; Answer in another tab is refused. The server ends a wrap-up that no tab ends (the page was closed or reloaded) after 90 seconds. Handing a call on (Return to queue, Transfer) wraps up the same way as a call ending, so the agent isn't offered the next caller while still finishing this one; the caller they returned isn't offered back to them for a minute; and returning a call with "Taking a break" puts them on Break.

An agent with no browser open can't take a call. When their last tab closes, or loses its connection for more than 20 seconds, they go Offline (a reload or a brief network drop doesn't count), and routing never offers a call to an agent whose browser is gone, even one whose connection vanished in a server restart. When a tab comes back, an agent taken Offline that way is Available again. A status they chose themselves, such as Break, is never changed, and an agent in the middle of a call stays on it.

Signing out sets the agent Offline at once and isn't allowed in the middle of a call (it would hang up on the caller). The next person to sign in on that tab starts with their own softphone and status.

### Queue opt-in

Agents choose which queues they're currently taking calls from via a header dropdown. Opt-in state is per-session; an agent can be a member of multiple queues but only active in a subset at any time.

### Contacts

- Automatic contact creation on first inbound call from a phone number.
- 360-degree view: interaction history, call timeline, custom fields, last-interaction timestamp, VIP status.
- Inline contact editing: name, company, notes, account tier.

### Live call view

When a call is active, the contact detail pane becomes the call workspace. Surfaces include:

- **AI triage summary**: what the receptionist collected before the agent joined.
- **Call controls** (below).
- **Event stream**: color-coded timeline of every call-lifecycle event (transfer, handoff, recording start, etc.) in real time.
- **Transcription feed**: AI-agent utterances streamed live via WebSocket.
- **Sentiment indicator**: the caller's tone as last reported by the AI, when it has reported one.
- **Conference participants**: live list of everyone in the conference with type badges (caller / agent / AI / supervisor).
- **Assist rail**: the AI assistant (Assist) and knowledge base search in a collapsible column beside the call (see "Real-time agent assist" below).

### Active Calls / Queue / Supervisor tabs

Agents navigate between focused views:

- **Contacts**: default landing; contact list + detail.
- **Active Calls**: all in-flight calls across the center, filterable by AI / human / queue.
- **Queue**: waiting calls in routing order.
- **Supervisor** (admin + supervisor only): floor overview with queue-depth charts, call distribution donut, and per-call monitoring.
- **Settings** (admin only): every configuration surface.

---

## In-call controls

### Self actions

- **Mute / Unmute**: WebRTC-level microphone toggle. UI state dispatches to either the SDK's `audioMute` or the outbound shim's `mute`, so it works regardless of which call shape is active.
- **Audio devices** (user menu): pick the microphone and speaker your calls use in this browser, with a live mic level and a test sound. Applies straight away, including to a call in progress (while you're muted, a new mic takes over when you unmute, so a muted agent is never heard) and to the supervisor's listen monitor. Choices stay in the browser; the speaker picker needs `setSinkId` (not Safari).

### Participant actions

All of the following operate on calls the agent is *on*:

- **Hold**: the caller hears a short announcement and hold music on a loop; the agent's mic and speaker are off for that call until they Resume. SignalWire has no hold command for a call leg (`calling.hold` is answered 200 and ignored), so it is built from pieces that work: the agent's browser silences its own leg both ways *first*, then `calling.play` loops the music on the caller's leg and `calling.play.stop` ends it. The UI can't claim "on hold" while the agent is live, and a failed resume keeps them on hold instead of talking over the music. Only the agent on the call can hold it; a supervisor can end a hold. Hold time is its own timeline segment, not talk time, and the transcript, event stream (including whether the music reached the caller) and call header all show it (`app/services/call_hold.py`).
- **Record**: on-demand recording of the call (both sides, stereo) until Stop or the end of the call. Production-shape deployments already record the whole call from answer (SWML `record_call`); this is the control for the rest, including the hosted demo, where whole-call recording is off. The caller hears the consent notice first, as at answer, when `recording.consent_enabled` is on (the default). The notice is in the caller's language when it's known (this call's, else the contact's documented one): English, Spanish or French, each with its own text (`recording.consent_message`, `.es`, `.fr`) and a voice that speaks it; anyone else hears English. An install that rewrites the English notice should set the other two as well. Built on the documented `calling.record` shape, with the required `control_id` and the `record.audio` wrapper; the audio defaults, which end a recording half a second after speech or on `#`, are switched off. The event stream shows when it's actually recording and when the file is saved, from SignalWire's record-status webhook. Button state hydrates from the backend so it reflects reality on mount.
- **Say to caller**: type a message and the caller hears it spoken (`calling.play` on the caller's leg, with the required `control_id`). The event stream confirms when it played or failed, from SignalWire's play-status webhook, since `/api/calling/calls` answers 200 whether or not a command ran. Owner/supervisor-gated, 500 characters, rate-limited.
- **Transfer**: blind transfer to a named colleague. The picker lists the team with who can take the call now (online and free) first; an optional note shows on their incoming-call banner, marked as a transfer from you. Your line hangs up, the caller hears "I'm transferring you now" and holds with music until they answer (their Answer brings the caller in), and a decline (or no answer) re-queues the call in its queue for anyone. A held caller is taken off hold first. To transfer to a **queue**, use Return to queue and pick the queue. Works on conference calls that came through a queue (`app/services/call_transfer.py`).
- **Live Translate toggle**: start or stop bidirectional real-time speech translation mid-call. Language picker lets the agent change the source or target pair without tearing down the session (stop + restart internally, since `live_translate` has no `update` action).
- **Request Backup**: queues another agent into the current conference. Uses the queue routing system to find an available agent. While the ring waits on them, no queue call is offered to them (it would replace the ring on their screen), and Decline ends the ring at once.
- **Escalate to Supervisor**: adds a supervisor to the conference with optional whisper (coach-only audio). Rings an Available supervisor first, else one who isn't taking queue calls but has a browser open and isn't on Break, on a call or already being rung; if nobody can answer, the agent is told so.
- **Return to Queue**: bounce the call back to a queue (same or different) with a reason code. The caller hears a handoff announcement ("let me connect you with someone better suited") and re-enters the hold queue; position announcements, re-dispatch and the hold-cap callback promise all apply, via the same SWML hold cycle first-time waiters use. Return count is tracked per call for analytics; the SLA clock is *not* reset (the caller's wait is their wait), and a soft cap of 2 returns forces escalation instead of infinite hot-potato.

### Observer actions (for calls you're not on)

Observer controls surface in the **Supervisor** tab and in the **Active Calls** list for calls the viewer isn't participating in. They are permission-gated separately from role. While a supervisor whispers or barges (their softphone is on that call), an Available supervisor shows as Busy, so routing doesn't offer them a call, and goes back to Available when it ends. Listening doesn't use the softphone and leaves their status as it is.

- **Listen**: silent monitoring. For AI calls, uses SignalWire's `tap` to stream audio to a WebSocket-backed AudioMonitor component in the viewer's browser. For human calls, does a silent conference join.
- **Whisper**: coach an agent mid-call with one-way audio. Joins the conference with SignalWire's `coach` member shape: the supervisor hears the whole room but is heard only by the agent's leg. Gated on `can_whisper`. (Agent-initiated whisper also exists via "Escalate to Supervisor".)
- **Barge**: insert yourself into the call with full audio. Silent-entry full-participant conference join; leaving never tears the call down. Gated on `can_barge`.
- **Take over**: step in on a call the AI is handling (from the caller's contact page). Your line joins the call's conference first; only once it's in does the call become yours, and the caller is moved out of the AI into the conference ("An agent is joining you now"). From then on it's an ordinary human call: End, Hold, Transfer, Backup, Record, Return to queue and wrap-up all apply, and a caller's hangup closes it. One person at a time: anyone else who tries is told who has it. If your line never connects, nothing changes and the AI carries on. Gated on `can_listen_ai_calls` (you take over a conversation you're allowed to listen to).

### Transfer to AI specialist

A human agent on a call can hand the call back to an AI specialist mid-conversation; the AI picks up the context and continues. Useful when a specialist agent needs to consult specific knowledge or run a structured flow before returning to a human.

---

## Live Translate (multilingual call bridging)

When a caller's language doesn't match any available agent's profile, the system auto-starts real-time speech translation on conference join. Five layered pieces share the same SWML `live_translate` primitive:

1. **Per-agent language profile**: agents declare what languages they speak in their user settings.
2. **Caller language capture**: the receptionist's `set_caller_language` tool (from the caller's stated or recognized language; see the limit under "Multilingual support") persists it to the call record.
3. **Router preference**: queue router prefers agents whose profile matches the caller's language.
4. **Auto-start on handoff**: when the selected agent doesn't match, translation starts automatically as the conference is joined. The caller speaks in their language; the agent hears English (or their primary language). Both directions translated, speech-to-text-to-translate-to-TTS, in real time.
5. **Agent control**: in-call toggle + language picker to start, stop, or swap the active pair on demand.

Translation belongs to the agent on the call. When the call moves on (returned to a queue, transferred, or the agent's line drops), the session stops, and whether to translate is decided again for whoever answers next: a Spanish-speaking agent gets no notice and no translation, an English-only one gets a fresh session in their language. A takeover decides it for the supervisor the same way. Assist works the same way: the next agent gets their own Assist (the workspace default), not the previous agent's, and the previous agent's choice to turn it off doesn't carry over.

Ten languages configured by default: English (US), Spanish, French, German, Italian, Portuguese (Brazil), Japanese, Chinese (Mandarin), Korean, Arabic.

---

## Real-time agent assist (Assist)

A per-call AI assistant for the human agent, built on SignalWire's `ai_sidecar`. Assist hears the live call audio and pushes help into the agent's UI without ever speaking on the call. It suggests what to say next, looks things up in the knowledge base and in your own systems, and prepares actions for the agent to confirm.

> **Off by default.** Assist is gated behind the `COACH_ENABLED` env flag (pre-release platform verb, per-minute billing). In hosted demo mode it also needs the hosted build to allow it for visitors, with that build's own limits. The KB Factbook below is independent of that flag and always available.

- **Modes**: off / on-request / auto, switchable during the call. Auto mode volunteers suggestions as the conversation develops; on-request answers only when asked.
- **Suggestions** stream into the Assist rail in real time as the sidecar observes the call; its knowledge base lookups show as cards with what it searched.
- **Tools from your systems**: bind an MCP gateway to "Agent Assist" in Settings > External Tools and Assist can call its tools during the call. A lookup (an order, a shipment, stock) runs at once and opens in a widget beside the rail, one tab per thing; the log gets a line that brings its tab forward. A tool that changes something (opening a return) is only prepared: it waits in the widget and runs when the agent clicks to confirm. A tool counts as a lookup when its name starts with a read verb such as `get_`, `list_`, `find_`, `check_` or `track_`; anything else waits for the agent. Turning Assist off closes the widget and discards what was prepared.
- **Scope and tools** (Settings > Agent Assist): say what Assist should pay attention to and which tools it may use. One set covers every call, and a queue can be given its own. Each set is a sidecar: it has a name, a scope you write in your own words (what it should pay attention to and leave alone), and a choice per tool: off, runs at once, or needs the agent's confirm. Each queue can use one sidecar, and one can be the default for every other call. With no sidecars, every call gets Assist with all the tools bound to it. Changes apply the next time Assist starts on a call; a tool turned off stops working at once.
- **Call controls as Assist tools**: Hold, Record and Translate are tools Assist has on every call, alongside the ones from your gateways. When the agent says "I'm going to put you on hold", or the caller turns out to be speaking another language, Assist puts the control in its widget as a one-click card (Translate names the language it heard). Each is off, needs a click, or runs at once, per sidecar in Scope and tools; with nothing set they need a click. The agent's own desktop carries the control out, through the same path as the button, so the button's state, the permission check and the audio behave as if the agent had clicked. Translate goes into the agent's own language and is not offered while translation is already on. For Assist to notice a caller speaking another language by itself, turn on "Follow whatever language is spoken" in Settings > Agent Assist: its speech recognition is otherwise set to the call's language and returns nothing for any other. (That setting uses the recogniser's `multi` mode, which works on `ai_sidecar` but is not in its documentation yet.) Without it, the agent saying "let me turn on translation, you are speaking Spanish" brings up the same card. A fourth, Callback, puts the caller on the Callbacks list with a reason Assist writes, when a call back is promised or asked for. Reacting to what the agent says needs "In Auto, also react when the agent speaks" turned on.
- **React when the agent speaks** (Settings > Agent Assist, off by default): the sidecar looks at a call when the customer finishes speaking. With this on, in Auto, it also looks after the agent's lines, so "let me check the tracking on that order" opens the shipment without waiting for the customer. It runs tools on those turns and gives no suggestion; it looks at the call about twice as often.
- **Room for the call**: while the agent is on a live call with Assist beside it, the contact list steps aside; a link above the contact's name brings it back.
- **Ask Assist**: Suggest next, Summarize so far, Handle the objection, or a typed question; every request is answered, grounded in the live conversation.
- **Starts from what is already known.** Assist is given the receptionist's summary of the call (who is calling, why, their intake answers, urgency) and the conversation so far, so it never suggests asking the caller for something they already said.
- **KB Factbook**: knowledge-base lookups surfaced alongside the conversation; in auto mode, the caller's latest utterances trigger a debounced KB search so relevant facts appear before the agent asks.
- **Settings > Agent Assist** (per workspace): the mode each call starts in (applied once when the agent's rail opens; an agent who turns it off keeps it off for that call), whether agents may change it, whether the rail opens expanded or collapsed, knowledge base search on/off (enforced server-side), and Assist's pacing and model.
- Permission-gated via `can_use_coach` (internal names keep "coach"); the Assist style preset is configurable by admins.

---

## Post-call review & wrap-up

When the call ends, the call detail view becomes the review workspace:

- **Wrap-up panel**: disposition code + free-text agent notes. The AI's post-prompt report auto-fills both as a starting point, marked with a "Captured by AI" badge (`wrap_up_source`); the agent's edits take over from there.
- **Recording playback**: inline audio player plus one-click download, straight from the call record.
- **Sentiment arc**: a per-call timeline of sentiment segments showing how the caller's tone moved across the conversation, alongside the overall score.
- **End-reason classification**: every call gets a deterministic technical ending (abandoned-in-queue, missed, caller-hangup, agent-hangup, premature-disconnect, failed, completed) distinct from the agent's business disposition. Drives the status chips in call history.
- **Full transcript + event timeline**: the complete record of what was said and what happened, in one place.
- **Routing history, from both sides.** Two persisted records answer "where did this caller actually go": *Transfers*, each transfer tool's resolved destination (assistant or human queue, which department, and why: chosen, no option named, confirmation declined) in decision order; and *AI sessions*, where each AI agent registers itself when it takes the call, so the list reads e.g. "Receptionist → Generic specialist (shipping)". Tool names alone cannot say this (a human-transfer request that resolves to the assistant logs the tool the model called), which is why both exist. Both render in Call Detail and are served to the synthetic-caller test harness.

---

## Supervisor & observer surfaces

### Supervisor tab

- Live list of every active call with visual indicators for AI-vs-human handling, sentiment, VIP status, and "needs attention" flags (sentiment-negative or duration-long).
- Queue depth bar chart and call distribution donut, rendered in real time.
- **SLA wallboard**: per-queue service level vs. threshold, abandon rate, offered/answered counts (24h), and longest current wait, pushed live over Socket.IO.
- **Agent scorecards**: per-agent table over a 24h/7d window: live presence, calls handled, average handle time, total talk time, average sentiment, and returns-to-queue. Supervisor/admin only.
- **Measured interaction history**: each continuous queue stay records entry, offers, declines, acceptance, exit reason, transport, and the original SLA clock across returns. AI, human, hold, and future consultation time have separate handling-segment types, so scorecards measure human talk time from its own segments rather than inferring it from one call timestamp.
- **Calls without a timeline**: timeline-backed calls are measured from queue attempts and handling segments; older calls go through a non-overlapping compatibility calculation, so dashboards are neither blank nor double-counted.
- Per-call monitoring entry: click to drill in and observe.

### Multi-agent conferencing modes

The conference infrastructure supports three join modes, selectable per-participant:

- **Monitor**: silent observer, no audio in either direction.
- **Backup**: full participant, added as a second handler.
- **Escalation**: supervisor joins with optional whisper (one-way audio to a specific agent).

Each mode is backed by SWML `join_conference` with the appropriate `muted` and `deaf` flags.

---

## Admin & configuration

The Settings tab is the complete configuration surface. Admin-only.

### Phone Numbers

- List every number on the SignalWire account with current routing status.
- One-click assign/unassign to the call center entry-point webhook.
- Automatic `swml_webhook` Fabric resource management, using SWML routing rather than the Twilio-compatible cXML path.

### Queues

- Create, edit, and delete queues.
- Configure routing strategy, SLA threshold, AI agent route, default priority, max wait cap (auto-callback enrollment), when a caller who hangs up counts against the service level (default: after 10 seconds), and whether a caller put back in the queue keeps their place (default: on).
- Assign agents to queues with per-queue skill levels (0 to 10) used by skill-based routing.

### AI Agents

- Each AI agent visible with its route and current knowledge-base binding.
- Change a knowledge-base assignment without touching code; agents query the binding at runtime.

### Knowledge Base

- Document Collections: create, edit, delete.
- Documents within a collection: create, edit, delete. Seeded with example content on first boot.
- Reindex ("Publish changes") to regenerate embeddings after content changes. The **Published** badge means a document is embedded and findable by the AI, not merely saved.

### External Tools (MCP Gateway integrations)

Bridge customer-owned MCP (Model Context Protocol) servers into agents. Each row is one configured connection to an MCP Gateway service that fronts one or more MCP servers; the tools the gateway exposes become SWAIG functions on the bound agents.

- Per-gateway: name, description, gateway URL, auth (basic / bearer token / none), optional services allowlist.
- Per-agent binding: pick which agents (receptionist, sales-ai, support-ai, the generic specialist, outbound-sales, outbound-support) should load each gateway.
- Connection test: probes the gateway's `/services` endpoint with the configured credentials and lists the services + tools it exposes inline. Confirms the connection is live before committing to the binding.
- Encrypted at rest: passwords and bearer tokens stored via the same Fernet helper as other secrets.
- Attached **per request** via the SDK's `mcp_gateway` skill from the call's workspace config: no code changes, no rebuild, no restart; gateway/binding changes apply to the next call.

**Bundled "DemoShop" gateway** ships in docker compose so the feature works the moment the cloner runs `docker compose up`. A small SQLite-backed e-commerce backend exposes eight tools: `find_customer_by_phone`, `get_order`, `list_recent_orders`, `track_shipment`, `start_return`, `list_products`, `find_product`, `check_inventory`. Pre-seeded customers, products, and orders. Pre-bound to the sales + support AI specialists. The cloner sees a working "Test" button on first login. Replace with a real gateway when ready (see `demo-mcp/README.md`).

The pitch: every CCaaS says "we integrate with Salesforce." That took them 18 months and breaks when Salesforce changes. We say: paste your gateway URL. Your AI has whatever tools you exposed, in production, today.

### White-label branding

Product name, logo URL and three palette colors (`branding.*` in SystemConfig) are editable in Settings and apply at runtime: the login page, header and agent desktop re-theme without a rebuild, and the AI agents pick up the company name in their prompts on the next call. Stock SignalWire branding when nothing is set.

### Cost meter

Every call row carries an estimate at published list rates for the metered pieces the estimator knows about (AI agent runtime, voice minutes, WebRTC minutes, conference minutes and recording; `pricing.*` in SystemConfig, overridable per workspace), shown in the live call view and totalled for the day in the dashboard. Transcription and translation are not yet priced in. It is an estimate with a visible disclaimer, not a bill.

### Webhook Event Log

Every inbound SignalWire webhook is logged as a `WebhookEvent` row and browsable from a dedicated Settings tab: filterable by event type, paginated, with expandable raw payloads. When a call misbehaves, the answer to "what did SignalWire actually send us?" is one click away instead of a grep through container logs.

### User Management

- List every user account with role, languages, subscriber link status, creation date.
- Inline quick-edit: role dropdown, languages preview (edit in detail modal).
- **Edit modal** for deeper configuration:
  - Role change (with self-edit safety)
  - Language multi-select
  - Hierarchical permissions with "Listen" as a parent category and per-scope children (AI calls / Human calls); standalone flags for Whisper, Barge, Control recording.
  - Visible "overridden" badges when a permission diverges from the role default.
  - Per-flag reset to role default, or whole-set reset.
  - Subscriber summary (read-only).
  - Delete user with stacked confirmation modal.
- Admin-scoped endpoint: only admins can edit other users; any authenticated user can edit their own languages via a self-serve endpoint.

---

## Security & access control

### Four roles

- **Admin**: full access to every configuration surface; can edit any user.
- **Supervisor**: sees the Supervisor tab and observer actions on other users' calls; no admin configuration access.
- **Agent**: participates in calls; default observer permissions are off.
- **Visitor** (hosted demo only): an anonymous demo persona: workspace-scoped admin surface with the destructive/platform routes carved out via `@require_full_admin`. Included in `SUPERVISORY_ROLES`, so supervisor surfaces also admit it in demo mode.

### Gating layers

- **Frontend tab visibility**: Settings admin-only, Supervisor tab for admin + supervisor, other tabs for all roles. URL-path guard redirects direct-URL access.
- **Backend blueprint-level gate**: every `/api/admin/*` route requires admin role via a single blueprint-before-request hook.
- **Per-capability permission flags**: `can_listen_ai_calls`, `can_listen_human_calls`, `can_whisper`, `can_barge`, `can_control_recording`. Resolved per-user as role defaults merged with per-user overrides.
- **`@require_permission` decorator**: enforces flags on specific endpoints (e.g., observer `monitor/start` gated on the appropriate listen flag based on the call's handler type).

### Audit safety

- Admins cannot demote themselves to a non-admin role (prevents lockout).
- Admins cannot delete themselves.
- Permission overrides are stored separately from role defaults so a "revert to defaults" action is always available.

---

## Recording, transcription, sentiment

### Recording

- AI calls auto-record via SWML.
- Human calls support on-demand recording start/stop.
- Recording URL stored on the Call record; inline playback + download in the post-call review view.
- Status endpoint lets the UI hydrate the button on mount so it reflects the real recording state.

### Transcription

- Real-time utterance stream from AI agents, relayed to the UI via WebSocket.
- Full transcript saved to the Call record.
- AI-generated post-call summary via the `post_prompt` mechanism.

### Sentiment

- AI agents can report sentiment events (score, reason, timestamp) during calls, through a tool they call at their own discretion. Calls where they don't have none.
- Sentiment indicator on the agent UI, shown once something is reported.
- Persisted for historical review and for supervisor "needs attention" flags.
- Post-call **sentiment arc**: per-call timeline of sentiment segments in the review view.

---

## Observability

- **Event stream per call**: real-time feed of every lifecycle event (transfer, recording, monitor start/stop, translate start/stop, agent join/leave) with color-coded types.
- **Socket.IO push updates**: contact updates, call updates, queue updates, sentiment updates and authenticated events, streamed to the frontend in real time.
- **Structured backend logs**: every SignalWire REST call logs its full request and response bodies. Errors include call IDs, user IDs, and SignalWire status codes for quick triage.

---

## Platform & infrastructure

### Stack

- **Frontend**: React 18 + TypeScript + Vite + Tailwind CSS + Radix UI primitives + Framer Motion + Zustand + TanStack Query.
- **Backend**: Flask 3 + SQLAlchemy + Alembic + Flask-SocketIO + Gunicorn (threaded workers).
- **AI Agents**: Python SignalWire Agents SDK, FastAPI-backed, running as a separate service.
- **Storage**: PostgreSQL 15 with pgvector (contacts, calls, queues, knowledge-base embeddings).
- **Cache/pub-sub**: Redis 7 (call-control state, queue agents, session tokens).
- **Reverse proxy**: Nginx (routes `/api/*`, `/socket.io/*`, `/ws/tap-stream/*`, and the agent-service routes to the right container).

### SignalWire integration

- **Call Fabric** for all voice: phone numbers, SIP endpoints, subscribers, conferences and routing resources are all addressable through one API.
- **SWML** (SignalWire Markup Language) for declarative call-flow definition, in use across every entry point.
- **Agents SDK** for AI agent definitions, SWAIG function tool-calling, Prompt Object Model, multilingual support.
- **REST SDK** (`signalwire-sdk`) for platform management: phone number configuration, subscriber CRUD, Fabric resource management, DataSphere access (`services/signalwire_client.py`). Call control (`services/signalwire_api.py`) drives the Calling API over direct HTTP.
- **Fabric resource auto-sync**: at boot (and on `POST /api/admin/fabric/sync-webhooks`) the backend re-points everything it owns at the current external URL: every phone number on one of its routes (AI receptionist, AI specialist, direct-to-queue, out-of-service), the Agent Conference resource, and any number whose messaging handler is the pairing webhook. Every page of the SignalWire inventory is walked, and all URL changes run under one lock so a slow boot sync can never undo an operator's re-point.
- **Runtime public URL** (`GET`/`PUT /api/admin/deployment/public-url`, platform admin): the origin SignalWire reaches the stack at is a runtime setting stored in SystemConfig, taking precedence over `PUBLIC_URL` in the environment. Setting it validates a bare https origin, re-points everything the app manages, and re-hosts what still pointed at the previous host, all under the same lock; no container recreate. A rotation made in `.env` gets the same re-host at the next start: boot compares the URL with the one the last sync used, and a re-host that fails stays owed to the next boot or `PUT`. The AI agents receive it per call through call-context. `GET` also reports the tunnel ngrok's local API advertises, as a suggestion.
- **Deployment card** (Settings > Phone Numbers, platform admin): shows the public URL and where it comes from, the tunnel ngrok is serving when it differs (one click to adopt it), a field to set a new URL, "Re-point everything", every other host still referenced in the project with a preview-then-apply re-host, and a prune of webhook resources the app created under old URLs that no number or address uses (`GET /api/admin/deployment/inventory`, `POST /api/admin/fabric/prune`, dry run by default; a resource is only a candidate if its route is ours, its host is not current, no number binds it and its only Fabric addresses are the auto-generated ones SignalWire gives every resource; a named address protects it).
- **Re-host** (`POST /api/admin/fabric/rehost`, platform admin): for everything else that shared the old tunnel. Given `from_host` and `to_host` it swaps the host on every phone-number script/status/message URL and every SWML/cXML webhook resource URL in the project, keeping scheme, credentials, path and query. Dry run by default; the response lists each change with credentials redacted.

### Deployment

- **Docker Compose** orchestrates the full stack locally: Postgres, Redis, Flask backend, Vite frontend, AI agents, the bundled DemoShop MCP gateway, Nginx.
- **Database migrations** via Alembic, applied at container boot; the first admin is seeded from `ADMIN_EMAIL` / `ADMIN_PASSWORD`.
- **Environment-based configuration**: a single `.env` file with SignalWire credentials, external URL, and feature flags. The backend refuses to boot on a missing secret rather than run on a known default.

### Hosted deployments

This repository is the clone-and-own product: one workspace, your SignalWire project, your numbers, accounts created by an admin. Every table carries a `workspace_id` and the ORM scopes queries to the active workspace, so the same code can host many isolated workspaces; the public build uses exactly one. SignalWire's own hosted demo runs a private extension on top of this code (visitor workspaces, phone-number pairing, seat pools, a reaper) that is not part of this repository. The extension seam is `backend/app/hosted.py`: every hosted-mode decision the public code needs goes through a hook there, with the single-workspace behaviour as the default.

### Developer experience

- **ngrok auto-integration** (`scripts/dev/start_ngrok.bat`): one command spins up a tunnel, writes the URL into `.env`, recreates the backend containers, and syncs the Fabric resource URL so inbound webhooks resolve to the fresh tunnel.
- **Swaig-test CLI** for testing AI agents locally without deployment.
- **Alembic migrations** apply cleanly on container boot.

---

## What's planned but not yet shipped

The items below are on the roadmap but not yet live, listed so this document is clear about scope.

- **Warm transfer with briefing**: agent-to-agent handoff where both agents talk before the first one leaves. Blind transfer to a named agent, with a written note, is available (see Transfer); warm transfer is harder because the handling agent's conference member ends the conference when they leave, taking the second agent with it. Request Backup covers "bring someone in" for now.
- **IVR callback opt-in**: "press 1 for a callback" while waiting. The agent-facing callback queue (schedule / claim / dial / outcomes) is live; the caller-initiated IVR entry path is not.
- **Transcript-synced recording scrubbing**: the inline player and download exist; click-a-transcript-line-to-seek does not.
- **Named routing profiles**: per-number routing modes (AI triage / AI specialist / direct-to-queue) exist; reusable named profiles beyond that do not.
- **Per-agent prompt editor**: decided against. Knowledge bases, external tools, queues, languages and branding are UI-editable; the agents' prompts and tools stay in code, where they are reviewed and tested (see "Architecture principle"). A new team gets the generic specialist, not a prompt box.
- **Localized confirmation prompts**: the receptionist's two code-asked questions (the human-or-assistant offer, and the yes/no confirmation when a caller's answer names both) are English-only today; a Spanish or French caller who reaches them hears English.
- **Post-call survey** via the SDK's survey prefab.
- **Outbound campaigns**: list upload, power dialer. (Answering-machine detection itself is in place: outbound AI calls and callback dials run `detect_machine`, so voicemail gets a short message after the beep and a clean hangup instead of the AI pitch.)
- **Video escalation.**
- **Visual SWML Builder**: drag-and-drop IVR flow editor. Deferred until the Tier 2 CCaaS gaps close.

Each item has a design note in the internal roadmap. They ship in an order that keeps the architecture coherent as it grows.

---

## Architecture principle

**Agents stay in code. Everything they query at runtime is configurable via UI without restart.**

Knowledge bases, queue config, routing rules, phone number assignments, user permissions, language profiles, external tool gateways: all editable from the admin UI. The AI agent code itself defines *what tools exist*; the data they operate over is yours to shape without redeploying anything.

That's what makes "platform you build on" real instead of a tagline.
