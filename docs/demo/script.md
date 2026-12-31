# prtrail launch demo v2: narration script

Voice: Kokoro v1.0 (local, offline), blend am_puck 0.65 + am_michael 0.35, speed 1.05. Generated per sentence and joined with 150 to 600 ms pauses. The product name is spelled "P R trail" in the TTS text only.
Post: high-pass 80 Hz, light compression, presence EQ, de-ess, subtle room. Music: original, composed as MIDI in code (D major, 112 BPM) and rendered locally with FluidSynth and the FluidR3 GM soundfont. The bed sits about 20 dB under the voice (sidechain ducked) and rises in pauses; short stings play where the voice is silent.
Video: 1920x1080, 30 fps, captured frame by frame in headless Chromium with virtual time (no real-time recording).

Sources for the numbers: LeadDev survey of 377 engineers and leaders (2026, sponsored by CodeRabbit). Failure examples are the documented cases in docs/spec.md, section "Every existing reviewer breaks in the same few places". The demo uses the bundled sample PR acme/docs-api #412 (`prtrail demo`), so no model is called.

## Scene 1: Title  (0:00.0, 8.4 s)

**On screen:** Title card. A light line and glow build with the riser; on the hit the prtrail logo pops with a ring and flash, then the wordmark and the line "Review a pull request the way a person reads it."

**Narration:** Meet prtrail. It reviews a pull request the way a person actually reads it.

**Music moment (0:00.0, 3.0 s, voice silent):** riser into a hit with the logo, then the bright hook.

## Scene 2: The problem  (0:08.4, 21.8 s)

**On screen:** Text card: "AI writes more code than anyone can review." Two numbers count up: 45% (call code review their biggest delivery bottleneck) and 70% (don't fully understand the AI-written code they approve). Source line: LeadDev survey of 377 engineers and leaders, 2026, sponsored by CodeRabbit. On the music hit an LGTM stamp slams onto the card and the screen shakes.

**Narration:** AI now writes code faster than any of us can review it. In a 2026 survey of 377 engineers, 45 percent said code review is their biggest bottleneck. And 70 percent? They don't fully understand the AI code they approve. That's not a review. That's a rubber stamp!

**Music moment (0:27.5, 2.6 s, voice silent):** hit with the LGTM stamp, one bar of groove and the hook.

## Scene 3: Why AI reviewers fall short  (0:30.2, 16.7 s)

**On screen:** Text card: five failure rows appear with the narration: Noise, Comments trickle in, Silent partial reviews, No intent, No sense of impact. A riser pushes the card in and washes it out into the next scene.

**Narration:** So, can AI reviewers help? Not really. They add noise. Their comments trickle in, round after round. Some quietly skip half the files, and still say no bugs. And none of them tell you what the change is for, or what it might break.

**Music moment (0:44.5, 2.2 s, voice silent):** riser and snare roll into a hit on the cut to How prtrail works.

## Scene 4: How prtrail works: the walk  (0:46.9, 13.7 s)

**On screen:** Card: "Start where the change is triggered. Walk it in call order." Chips route, job, command. A flowchart builds node by node: POST /documents, create_job(), publish("job.created"), ExtractionWorker.handle(), finish(). Pill: live on 127.0.0.1:4317.

**Narration:** prtrail works differently. It starts where the change is triggered. A route, a job, or a command. Then it walks the code in call order, just like a real request. And as it walks, a flowchart grows, live, right in your browser.

## Scene 5: How prtrail works: trust  (1:00.6, 16.2 s)

**On screen:** Card: four rows appear: Disprove before show; Anchored to a line; 7 findings at most; Coverage on the verdict (under 90% means Can't judge).

**Narration:** Every finding has to earn its place. A second check tries to disprove it. And its code is pinned to an exact line. Seven findings at most, and weaker ones go to a drawer, not the trash. And coverage sits right on the verdict. Below 90 percent, it simply says: can't judge.

## Scene 6: How prtrail works: you stay in charge  (1:16.8, 16.3 s)

**On screen:** Card: rows appear: At most 3 questions to you; Rule-based verdict, traceable scores; Copy fix brief; Runs locally, your own key. On the music hit the rows fly out and "Let's see it run." pops in with a burst.

**Narration:** And you stay in charge. It asks you three questions, at most. The verdict follows fixed rules, and every score traces back to code. Then copy a fix brief for your coding agent. And it all runs on your machine, with your own key.

**Music moment (1:29.9, 3.1 s, voice silent):** tom pickup, hit and full-band hook under "Let's see it run.".

## Scene 7: Demo: saved sessions  (1:33.1, 10.6 s)

**On screen:** Sessions list. The cursor glides over the cards, the view eases in on acme/docs-api #412, eases back out, and the cursor clicks Open.

**Narration:** Let's try it on a sample! Every review is saved as a session. This one's pull request 412 on acme docs API. It moves text extraction into a background worker.

## Scene 8: Demo: the live walk  (1:43.7, 8.5 s)

**On screen:** Live tab of a fresh replay, driven event by event in step with the capture: phase bar advances, files get sorted, the view eases in on the flowchart as it grows.

**Narration:** Here's the review, running live. Files get sorted by kind. Then the walk starts at the entrypoint, and the flowchart fills in, step by step.

## Scene 9: Demo: the story  (1:52.2, 8.2 s)

**On screen:** Guided review story screen. Gentle zoom on Before and After, then a smooth scroll to the real request and What to watch.

**Narration:** Every review opens with the story. What changed, and why. Before and after. A real request through the new code. And what to watch.

## Scene 10: Demo: publish before commit  (2:00.4, 16.5 s)

**On screen:** Cursor clicks Start, then Next twice to step 3. Zoom on the code with line 58 highlighted, then on the Finding box, then on all four boxes as the cursor touches Intent, Finding, Better way and Evidence.

**Narration:** Press Next to walk the change in call order. Step three. Look at line 58. The job event is published inside the database transaction. So a fast worker can go looking for a job that doesn't exist yet! You get the intent, the finding, a better way, and the evidence.

## Scene 11: Demo: the worker runs twice  (2:16.9, 11.6 s)

**On screen:** Click Next to step 4. Zoom on line 22, then on the Finding 2 box; the cursor points at confirmed, then high.

**Narration:** Step four, the worker. The queue can deliver the same event twice, and nothing stops a second run. So one document gets processed, and billed, twice. Confirmed. High severity.

## Scene 12: Demo: the flowchart  (2:28.5, 6.8 s)

**On screen:** Zoom into the flowchart panel; the cursor traces POST /documents, publish(), ExtractionWorker.handle() and finish(), each with its finding badge.

**Narration:** Now step back. The flowchart shows the whole path, with each finding pinned to the step where it happens.

## Scene 13: Demo: findings and the demoted drawer  (2:35.3, 11.4 s)

**On screen:** Click Findings. Zoom on the first finding's chain, then on the finding budget (3 shown of a 7 budget). Scroll down, open the Demoted drawer, point at Missing auth on route.

**Narration:** The findings tab lists all three. Each one has a chain, from input to consequence. Two weaker ones failed the disprove step. They wait in the demoted drawer, so you can judge them yourself.

## Scene 14: Demo: answer a question, watch the verdict move  (2:46.7, 20.1 s)

**On screen:** Click Verdict and coverage. Zoom on the Provisional header. Scroll to the question, click "No, fail once", then Send answer on the music hit. The header changes from Needs rework to Merge after fixes and turns final; the view eases in on it, then on the verdict card with "Changed from" and the answer as the reason.

**Narration:** Now, the verdict. It's still provisional, because one open question decides it. Should a failed extraction be retried? Let's answer. No, fail once. Now watch the header. Needs rework just became merge after fixes! And it's final, with your answer recorded as the reason.

**Music moment (2:57.8, 2.8 s, voice silent):** rising glockenspiel and brass run, fill and hit as the verdict flips.

## Scene 15: Demo: coverage and unknowns  (3:06.8, 13.6 s)

**On screen:** Scroll to Coverage (96% ring, 183 / 190 lines, per-kind table), zoom on the Not reviewed note, then on Unknowns with Impact if wrong.

**Narration:** Below that, coverage. 183 of 190 changed logic lines were reviewed, and the seven it skipped are named. Then the unknowns. What it couldn't know, what it assumed, and what changes if it's wrong.

## Scene 16: Demo: cost  (3:20.4, 7.2 s)

**On screen:** Click Cost. Cursor on By phase, then zoom on Total cost $1.84.

**Narration:** The cost tab tracks every token, by phase and by model. This whole review? A dollar eighty-four.

## Scene 17: Demo: copy fix brief  (3:27.6, 13.4 s)

**On screen:** Click Copy fix brief. Point at the findings list, pick Claude Code, the cursor walks the How to work steps, then clicks Copy on the music hit. A riser carries into the end card.

**Narration:** Finally, copy a fix brief. Pick the findings, pick your agent, and paste. Your agent checks each finding first, learns why the code looks this way, and waits for your yes.

**Music moment (3:38.5, 2.4 s, voice silent):** riser and roll into a hit on the end card.

## Scene 18: Close  (3:41.0, 18.6 s)

**On screen:** End card: pipx install git+https://github.com/anupam8nith/prtrail.git, prtrail demo (30 seconds, no key), prtrail review <PR>. Tagline: Stop rubber-stamping. Start reading. Outro hook, then fade to black.

**Narration:** prtrail is open source. Install it from GitHub with pipx. Run prtrail demo, and you're looking at this in thirty seconds. Then point prtrail review at your own pull request. Stop rubber-stamping. Start reading!

**Music moment (3:55.0, 4.6 s, voice silent):** two bars of the full hook, final chord, fade.

Total running time: 3:59.6.
