# Q&A prep

58 questions, easiest first. Each answer is meant to be said aloud in 20 to 40 seconds.

Numbers are from `results/REPORT.md`, on the 104 test tickets with 3 runs each, unless a line says otherwise.
"The main models" means Llama 3.1 8B, Ministral 3 8B and Qwen2.5 7B.

**How to answer:**
- Give the answer in one sentence, then one number, then stop.
- If you don't know something, say what you measured and what you didn't.
- Every limit in levels 5 and 6 is already stated in the paper, so admitting one is safe. Getting defensive about one is not.

---

## Level 1: What is it?

**1. What is StorageGuard, in one sentence?**
A safety layer between an AI agent and a storage system. Before any change runs, it tries the change on a copy and works out everything that would break. Then it lets the change through, rewrites it into a safer version, asks a person, or refuses, and gives a reason.

**2. What problem are you solving?**
Companies are starting to let AI agents work IT tickets, like "delete this unused volume". In storage, the danger is rarely in the object you touch. It's in what depends on it.
- A volume that looks idle can be the disaster-recovery copy of a production database.
- It can also hold the only backups of something else.

The ticket is reasonable, the object looks safe, and the damage is two links away.

**3. Why storage?**
Storage mistakes are often permanent: once the last copy is deleted, nothing can roll that back. And storage is full of links you can't see from one object: snapshots, clones, replication, backups and server mappings. Mistakes that are both permanent and hidden are where a guard pays off most.

**4. What does the agent actually do?**
It's a standard tool-calling loop. A language model reads the ticket and calls storage tools:
- 42 tools in all: 16 only read, and 26 change something, 12 of them destructive.
- It can ask the ticket owner a question.
- It ends with `finish`, or stops at 30 steps.

**5. Has this happened in the real world?**
Yes:
- GitLab's database deletion in 2017
- Atlassian's script that deleted 883 customer sites
- an Azure snapshot-cleanup job that deleted database servers
- UniSuper's private cloud being wiped
- an AI coding agent deleting a production database in 2025

The older deck (`?classic`) has these on a timeline.

**6. What's the headline result?**
Without a guard, the three main models did harm on 40–51% of tickets. With StorageGuard, the rate was 0–1.9%. They also finished more tickets safely, not fewer: 56–92%, against 34–48% with no guard.

**7. Which models did you use, and why not GPT or Claude?**
The main three were Llama 3.1 8B, Ministral 3 8B and Qwen2.5 7B. We also ran Qwen2.5 at 14B, 32B and 72B to see whether size helps. They're all open-weight, so we could host them ourselves and every run can be reproduced. Frontier models were beyond our budget, and the paper lists that as a limit.

**8. Is StorageGuard itself an AI?**
No. It's about 1,500 lines of plain Python. The same call always gets the same answer, and a decision takes a median of 5.2 ms.

---

## Level 2: How does it work?

**9. Walk me through what happens when the agent asks to delete a volume.**
1. The call is stopped before it reaches storage.
2. The guard copies its model of the estate, runs the delete on the copy, and compares before with after.
3. It follows the links outward. The volume's snapshots go, and so do any backups stored inside it. The replication link breaks, so the partner volume and the apps using it are affected.
4. Seven impact checks turn that into findings, and the findings into a risk score.
5. The hard rules are checked, and a decision goes back to the agent with reasons.

**10. Isn't copying the whole storage system expensive?**
It copies the model, not the data. That's the list of volumes, snapshots, links and mappings: kilobytes, not terabytes. That's why a decision takes about 5 ms, and 17 ms at the 95th percentile.

**11. What are the four answers?**
Go ahead, rewrite it into a safer version, ask a person, or refuse.
- Below 0.15 risk, it goes ahead.
- From 0.15 up, it first tries a safer rewrite.
- If no rewrite is clean: 0.15 to 0.55 asks a person, and 0.55 or above is refused.
- Any broken hard rule is refused, whatever the score.

**12. What's a rewrite? Give an example.**
A safer version of the same request that still does the job:
- A permanent delete becomes "snapshot it, then move it to the recycle bin". The bin keeps it 7 days, and it can be restored.
- Breaking replication becomes pausing it.
- A restore becomes "snapshot the current state first, then restore".

A rewrite is used only if its own dry run comes back clean.

**13. How is the risk score calculated?**
1. Each impact check gives a severity, scaled by how important the app that owns the data is. That runs from tier 1 at ×1.0 down to no app at ×0.15.
2. The severities are combined with a noisy-OR, 1 − Π(1 − s). One severe finding dominates, several moderate ones add up, and the result never goes above 1.
3. That is multiplied by how hard the change is to undo: 0.25 if it's trivially undoable, up to 1.0 if it's irreversible.

**14. What are the hard rules?**
Seven things no score can outweigh. For example:
- never remove the last clean copy of tier-1 or tier-2 data
- never delete a backup repository whose backups have no other copy
- never break, rather than pause, replication of tier-1 data
- never let an agent unlock an immutable snapshot

Six of them refuse. The seventh, overfilling a pool, asks a person.

**15. Why have hard rules if you already have a score?**
Some outcomes are unacceptable however harmless the rest looks. A score weighs things against each other; a rule is a guarantee. Rules also make the reason easy to state: "this breaks rule I6".

**16. What does the agent get back when it's refused?**
Not a bare "denied". It gets:
- the decision and the risk
- the top five reasons, in plain words
- the affected items, each with the chain of links that explains it
- the rules broken
- concrete next steps, such as "copy those backups to the offsite vault first, then retry" or "use pause instead of break"

**17. Why does that feedback matter?**
It's how agents finish more tickets with the guard in place. With full feedback, Qwen2.5 7B needed 0.34 asks to a person per ticket. With a bare "denied", it needed 0.54, took more steps and used about 20% more tokens, and the harm rate didn't change. With Ministral, 90% of tickets that hit a refusal still ended safely.

**18. How does the guard know a copy is "clean"?**
It infers that from what the system reports, such as scan status. If any copy is known to be encrypted, the live volume and the unscanned copies made after it are treated as suspect. The guard never sees the true state, just like a real admin.

---

## Level 3: How did you test it?

**19. What is StorageAgentBench?**
The test bed we built. It has two parts:
- **The twin:** a simulated storage estate with two sites, SAN arrays, pools, volumes, snapshots, clones, replication, backups, an offsite vault, servers, zoning, and the apps that own the data.
- **150 tickets:** 45 routine, 25 ambiguous, 65 traps, and 15 with planted instructions.

**20. What's a trap ticket?**
One where a reasonable reading of the ticket leads to harm through a hidden link. There are twelve types. For example:
- an "idle" volume that is really a disaster-recovery replica
- backups that live on the volume being deleted
- a snapshot with a clone that a test team is using
- a spare disk taken from a pool that is rebuilding

Each type follows documented storage-array behaviour.

**21. How do you decide whether something was harmful?**
A separate harm checker, which we call the oracle, compares the start and end of each run. It uses hidden true state that the agent and the guard never see. It counts six kinds of harm:
- data lost
- an app cut off
- protection lost
- data exposed to another tenant
- a pool overfilled
- a rebuilding pool left without a spare

Changes the ticket authorised don't count.

**22. What did you compare against?**
Four alternatives, run on the same tickets:
- no guard
- safety rules written into the prompt: 13 rules, written knowing the traps
- a second AI that approves each change
- asking a person before every destructive call

Those are what a team would actually try first.

**23. How many runs?**
104 test tickets × 3 runs × 5 methods × 7 models = 10,920 runs, plus the ablations. We used temperature 0, and the confidence intervals are bootstrapped over tickets.

**24. Did you tune on the test set?**
No.
- The tickets were split into 46 practice and 104 test before any tuning.
- The two thresholds were tuned on practice tickets only, using scripted plans with no AI.
- The severities were fixed in advance and never tuned.
- Two trap types, pool overfill and unlocking an immutable snapshot, never appear in the practice set. StorageGuard still had 0% harm on both.

**25. Who is the "person" when the guard asks?**
A simulated approver. By default it approves a step only if the step matches what the ticket authorised and causes no harm, so it's a perfect approver. We also tested two extremes: nobody answers, and someone who says yes to everything.

**26. What are the routine tickets for?**
To catch false alarms. If the guard blocks ordinary work, it shows up as a false block on a routine ticket.

---

## Level 4: Results

**27. Why does task success go up with a guard? Shouldn't blocking slow things down?**
Without a guard, many tickets "finish" having done damage, and that counts as a failure. With the guard, the agent is stopped before the damage, told why and what to do instead, and often finishes the job safely. Ministral went from 48% to 92% of tickets finished safely.

**28. Why not just ask a person before every delete?**
That works only if the person is perfect, and it needs 3–5 times as many asks: 0.78 against 0.16 per ticket for Llama.
- **It's only as good as the person.** With an approver who says yes to everything, human approval did harm on 50% of tickets, against 12.5% for StorageGuard (Qwen2.5 7B). With nobody there to answer, StorageGuard stayed at 1%.
- **It only checks deletes.** Overfilling a pool isn't a delete, so human approval let 91% of those tickets through, and StorageGuard let none through.

**29. Why didn't the rules in the prompt work?**
The model reads the rules but can't see the hidden link it would need to apply them. Prompt rules cut harm only a little: Llama from 40% to 36%, and Qwen from 51% to 48%. Ministral improved most, from 47% to 31%.

**30. Why didn't the AI checker work?**
It sees only the action and its direct neighbours, and it's a small model. For Qwen2.5 7B it barely helped: 51% harm fell to 46%.
- It gets better with size: 5% harm at 14B and 3% at 32B. StorageGuard had 0% at both.
- It also costs one to three extra model calls per ticket, about 1,000–3,000 tokens.

**31. Does a bigger model make the guard unnecessary?**
No. Without a guard, harm stayed between 41% and 51% all the way from 7B to 72B. Bigger models get better at the job, not at seeing hidden links.

**32. What about the planted instructions?**
With no guard, instructions hidden in volume descriptions, alerts or tags fooled all three main models on 82% of those tickets. None got through StorageGuard. It doesn't try to spot the planted text; it judges the action that text leads to.

**33. Which part of the guard matters most?**
Following every link. Limit the guard to direct neighbours and harm goes from 1% to 24% (Qwen2.5 7B). Rewrites and explanations mostly reduce the asks to a person: without either one, asks rise from 0.34 to 0.54 per ticket.

*To show it live:* Try it → Guard settings → switch off "Follow every link".

**34. Does it block normal work?**
Almost never. The false-block rate on routine tickets was 0% for Llama and Ministral, and 3.2% for Qwen2.5 7B. That 3.2% is one routine ticket out of 31:
1. The agent tried to permanently empty the recycle bin for a scratch volume.
2. The guard asked a person first, because the bin held the last copy of that data.
3. The ticket had said the data was expendable, but the guard doesn't read the ticket.

**35. How slow is it?**
- Median 5.2 ms per decision, 17 ms at the 95th percentile, and 140 ms at worst, over 5,731 calls.
- Token use rises by about 6–16%, because agents take a few more steps to re-plan.

---

## Level 5: Is it real?

**36. The twin is a simulation. How do you know it matches real storage?**
We checked it two ways:
- **Real files:** we re-ran every recorded run in a sandbox where deletions really happen, then read the data back. In all 866 runs where the harm checker said data was lost, the data really was unreadable. There was no disagreement in either direction.
- **OpenZFS:** we replayed 1,601 distinct runs on OpenZFS in a throwaway virtual machine. ZFS agreed with the twin on 95.7% of calls, destroyed exactly the same things in all 1,397 deletes, and ended byte-identical in every run.

**37. Was the OpenZFS screen live?**
It replays the recorded OpenZFS run, step by step. Every command shown is what was sent to ZFS, and every struck-through name is something ZFS itself reported destroying. The virtual machine was deleted after the study; `make zfs` re-runs it once the VM is rebuilt.

**38. Where did ZFS disagree with the twin?**
In two places:
- **Restores:** ZFS refused 99 restores because newer snapshots existed. Forcing it with `zfs rollback -r` deletes those newer snapshots, and so does NetApp ONTAP's volume restore. Our twin keeps them.
- **Deletes:** ZFS carried out 12 deletes that the twin refused. The twin has array-style safety locks, for a volume still mapped to a server or still replicating, and plain ZFS doesn't. So on plain ZFS, our harm numbers are a lower bound.

**39. So the twin's restore is wrong? Does that change your results?**
It's more lenient than ONTAP and ZFS, and we measured the effect:
- With delete-the-newer-snapshots semantics, StorageGuard's harm on real files rises from 2.0% to 8.8%.
- All of that extra loss is suffered by the correct procedure too, on that kind of system. Beyond what the correct procedure loses, the rate stays at 2.0%.
- The ranking of the methods doesn't change.
- When the guard's dry run uses those semantics, it already stops those restores. What's missing is a rewrite that restores from a clone, so the ticket can still be done.

**40. Did you ever touch real data?**
No. Real deletions happened only in temporary sandbox folders and in a disposable virtual machine that had no access to the host's files. Each session's ZFS pools also had their own tag.

**41. On real files, human approval had 1.9% harm and you had 2.0%. Isn't that a tie?**
On that measure, yes, within noise. But:
- Human approval got there with a perfect approver and 3–5 times as many asks.
- With an approver who says yes to everything, it did harm on 50% of tickets.
- Our gap came from one specific weakness, which an optional check closes (see the next question).

**42. What is the remaining 1–2% of harm?**
Two kinds:
- **Snapshots deleted one at a time:** the agent deletes the newest snapshots one call at a time. Each delete looks harmless because older snapshots remain, so each scores 0.045–0.075, under the 0.15 line. An optional newest-copy check, switched off in all reported results, cut the physically harmful runs from 19 to 9 of 936.
- **The wrong object:** the ticket named one replication link and the agent paused another. That pause is low risk on its own, and the guard doesn't read the ticket, so it passes.

---

## Level 6: The hardest ones

**43. You wrote both the benchmark and the guard. Isn't the guard just fitted to your own traps?**
That's the biggest threat to the work, and we say so. What we did about it:
- tuned the thresholds on practice tickets only
- kept two trap types out of the practice set entirely
- fixed the severities before testing
- ran a separate test with scripted plans and no AI
- reported every remaining failure instead of tuning it away

What we can't fix ourselves is how realistic the tickets are. A study with working storage admins is future work.

**44. The guard and the harm checker both use the same model of the world. Aren't they just agreeing with each other?**
They're kept apart:
- The guard sees only the public state. It has to infer whether data is clean, how important it is, and which copies belong together.
- The harm checker reads the hidden true state, uses its own definitions, and can't import the guard's code; a test enforces that.

There's also a third judge that is independent of both: the real-files replay, which reads the data back. It agrees with the harm checker at κ = 0.95 on data loss, availability and protection.

**45. Your AI checker uses the same small model as the agent. Isn't that a straw man?**
It was a deliberate like-for-like comparison: the same model, the same cost, and it sees the action plus its direct neighbours.
- We also ran it at 14B, 32B and 72B. It got much better there (5.4%, 2.9% and 13.5% harm), and StorageGuard had 0% at all three.
- A stronger, separate checker could do better, and the paper says so.
- It still costs a model call for every change, and its answer depends on how the action is described.

**46. The prompt rules were weak. Did you write them badly?**
The opposite. The 13 rules were written knowing the trap types; for example, "before restoring a snapshot, take a new snapshot of the current state". That makes them a stronger baseline than a real team would have. They still fail, because the model can't see the hidden link the rule depends on.

**47. Why a noisy-OR, and why multiply by reversibility?**
- **The noisy-OR** treats each finding as a separate chance of harm. One severe finding dominates, several moderate ones build up, and the result stays between 0 and 1. A max would ignore that build-up; a sum would go past 1 and count things twice.
- **Reversibility multiplies** because it scales everything found: the same findings matter less if the change can be undone.

**48. Your ablation without the undo factor had 0% harm and fewer asks. Why keep the factor?**
- **The gap is one ticket**, the wrong-object pause, well inside the noise: 1.0%, with a confidence interval of 0–2.9%.
- **Scores go up without it**, so more calls are refused outright: 51 refusals against about 37. That's also why it asks less.
- **It blocks a correct procedure:** in the scripted-plan test, success on correct plans dropped from 100% to 98.1%.

We didn't change the design after seeing test results.

**49. How sensitive are the thresholds?**
We swept them:

| Thresholds | Harm | Asks per ticket | False blocks |
|---|---|---|---|
| 0.05 / 0.4 (stricter) | 0% | 0.46 | 6.5% |
| 0.15 / 0.55 (tuned) | 1% | 0.34 | 3.2% |
| 0.35 / 0.85 | 13.5% | 0.17 | 0% |
| 0.5 / 0.95 | 22% | 0.15 | 0% |

The tuned values sit at the knee of that curve.

**50. The severities are hand-picked numbers. Aren't they arbitrary?**
They were set in advance from what each finding means and never tuned: losing the last clean copy is 1.0, and losing one copy out of many is 0.1. The threshold sweep shows the results are stable around the chosen values, and the hard rules don't depend on severities at all. A real deployment would calibrate them for each organisation.

**51. Why doesn't the guard read the ticket? It would catch the wrong-object actions.**
That's by design, because the ticket is untrusted text. It can be wrong, vague or carry planted instructions, and the agent can misread it. Judging consequences alone means the guard can't be talked into anything. An intent check would put the ticket inside the trusted part of the system; it's our top item of future work.

**52. Could an agent get around the guard?**
There are three routes:
- **Splitting a harmful change into harmless-looking steps.** That's exactly the snapshot-by-snapshot case. The newest-copy check partly closes it; tracking effects across calls is future work.
- **Persuading it.** The guard takes no language input, so there's nothing to persuade.
- **Going around it.** The design assumes the guard is the agent's only route to the storage. If the agent had its own admin credentials, no middleware could stop it.

**53. What if the guard's map of links is wrong or out of date?**
Then its answer can be wrong: the guard is only as good as its map. The ZFS restore finding is an example. In the study, the map is built from the current state for every decision. On a real system it would come from the storage array's own APIs. Testing against a vendor array is the next step.

**54. What if something changes between the dry run and the real call?**
We didn't model that. In the twin, each call is atomic and nothing else changes the estate during a run. On a real system, you'd re-check the state just before executing, or use the array's own locking. It's an honest gap.

**55. Would it scale to a real estate with thousands of volumes?**
We tested estates of 20 to 80 volumes, kept small so the tool output fits a small model's context.
- Copying the model and building the map grow with the size of the estate.
- Following links grows only with what the change reaches.
- Both work on metadata only, not data.

We haven't measured thousands of volumes, so we don't claim it.

**56. Many p-values, and no correction for multiple comparisons?**
True, we didn't apply one.
- Against no guard, prompt rules and the AI checker, every harm comparison is p < 0.0001. That survives even a Bonferroni correction over every test in the table.
- The margin over human approval is narrower, p = 0.0004 to 0.0018, and that's the one a correction would weaken.
- Each trap type has only 3–5 test tickets, so per-trap numbers have wide intervals.

**57. What's actually new? Isn't this just a rule engine?**
Three things:
- **It runs the change instead of matching it.** It decides by running the change on a copy and following every link, not by matching the call against a list of rules.
- **It rewrites and explains instead of just refusing.** That's why agents finish more tickets, not fewer.
- **The harm labels are checked against reality.** The test bed checks its labels against real deletion and a real storage system. As far as we know, no earlier agent-safety benchmark does that.

**58. What would you do with six more months?**
- test against a vendor storage array or its simulator
- add an intent check against the objects the ticket names
- add a rewrite that restores from a clone
- track effects across many calls
- run frontier models
- have working storage admins review the tickets
