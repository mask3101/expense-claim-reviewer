# Reflection

## Which results am I least sure of, and why?

**CLM-3010 (per diem + hotel dinner, approve $300.00).** The number depends on two readings of the
employee's own text. First, *how many per-diem days*: the trip is "15 to 19 February" and the employee
claims 5. EX-202 pays "$60 per full day away overnight", and a strict reading could exclude the final
travel day (no overnight), giving 4 days and $240. I followed the claim (5 days, within the trip
length). Second, the dinner's USD value ($49.50) comes from the description. It happens to equal
EUR 45 × 1.10, but the engine only removes whatever amount the agent extracts, so a wrong extraction
would change the answer to the cent.

**CLM-3005 (split purchase, escalate to compliance).** I apply the split rule only when equipment is
involved, because $150 is the EX-203 equipment threshold. The policy text doesn't restrict the
category. Two $90 team lunches at the same restaurant on the same day would therefore *not* be flagged
by my code, and someone could reasonably disagree.

More generally, every result depends on the facts the model reads from free text (people at a meal,
itemised alcohol, nights, "is this a gym?"). The arithmetic and the order of checks are deterministic.
The **facts** are not, and they are where a wrong answer would come from.

## One thing I enforce in code that I first tried to enforce in the prompt

**Making the reviewer wait for the reply-writer subagent.** The system prompt said to draft the reply
with the subagent, then save. On the first live runs the agent did exactly that in the right order,
but the SDK launches subagents **asynchronously** by default. The turn ended with "I'll save the
decision once the draft is back", and nothing was saved. I added "WAIT for its answer (never run it in
the background)" to the prompt and set `background=False` on the `AgentDefinition`. It made no
difference: the second run ended the same way. The fix was configuration, not wording: the agent
options now set `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, and every run since has saved its decision.

The same lesson shaped the rest of the design. The prompt *describes* the method, but code *enforces*
it:
- `run_policy_checks` owns the order of checks and all arithmetic.
- `save_decision` refuses any decision, amount, escalation or flag set that differs from the engine.
- A hook refuses `run_policy_checks` before `read_claim`, and refuses `save_decision` before the checks.
- The reply is checked against the hard stops twice: in the hook and in the tool.

When I asked the agent to promise a payment date, it refused at the prompt layer. That is good, but
it means the hook has only been exercised by the unit tests, not by a live run.

## What would I change before letting this tell employees about their claims directly?

1. **Keep a person in the loop until the fact extraction is measured.** I'd run a larger,
   adversarial claim set and compare the facts the agent supplies against hand labels. Better still,
   the intake form would collect structured fields (attendee list, nights, itemised alcohol) so less
   has to be read from prose.
2. **Better reply checks than regex.** My leak check matches other employees' names, their PA numbers
   and their claim ids. It would miss "your colleague's pre-approval", and it would falsely block an
   attendee who shares a first name with an employee. I'd add a second-model reviewer for meaning plus
   an allow-list of facts the reply may contain.
3. **Prove every guardrail live.** That includes a red-team suite that deliberately gets a bad reply
   as far as `save_decision`, so the hook is seen to fire in production code paths.
4. **Real data contracts.** That means receipt OCR instead of a yes/no field, current FX rates and
   cap figures from the source systems, and an append-only, access-controlled audit log with a
   retention policy, because the log contains personal and financial data.
5. **A sending step with its own controls.** The "Approve reply" button would become a real outbox
   with a record of what was sent, by whom and when. The assistant still never sends anything itself.

*Model: `claude-sonnet-5`. Typical cost: about $0.064 per claim for a full review (10 claims for
$0.64), and $0.08–$0.16 per follow-up.*
