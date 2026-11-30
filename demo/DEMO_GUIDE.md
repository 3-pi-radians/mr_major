# Demo guide: Warehouse Dispatch Planner (LLM + Z3)

Each `caseN/` folder contains:

- `input.xlsx`: orders (Orders sheet) and trucks (Fleet sheet) in one file. Upload it in the **Orders** box; the Fleet box can stay empty.
- `request.txt`: the text to type in the app.
- `screenshots/`: what the app showed when we tested this case. Use them as a backup if the internet or Groq fails.

All expected results below were checked twice: by the Z3 solver plus the independent referee, and by running every case in the real app with the Groq model.

---

## Before the demo

```bash
cd ~/me_major
source .venv/bin/activate
streamlit run app.py
```

1. In the sidebar, keep provider **groq** and paste the Groq API key.
2. Click **Show rulebook** once to check the page works.
3. Keep this guide open next to the app.

**Tips**
- Upload a case's `input.xlsx` in the **Orders (Excel, CSV or JSON)** box. To switch cases, remove the old file (the ✕) and upload the next one.
- After typing in a text box, click outside it before pressing a button.
- If you have several valid plans, the **first plan** can differ between runs. That's fine: any valid plan is correct. The **best plan** numbers (orders delivered, average departure, trucks, trips) are always the same.
- Each click calls Groq (2–10 s). If Groq says "rate limit", wait about 30 s and click again.

---

## Suggested order (about 12 minutes)

Don't show all 12 cases. Tell a story:

| # | Show | Why | Time |
|---|---|---|---|
| 1 | **case1** basic plan + best plan | What the app does | 1.5 min |
| 2 | **case4** instructions in English | The LLM's job: English → rules | 1.5 min |
| 3 | **case6** impossible instruction | Z3 *proves* it's impossible and says why | 2 min |
| 4 | **case5** not enough capacity | Conflict explanation + best partial plan | 1 min |
| 5 | **case8** route rules | New rules R10/R11/R14 | 1 min |
| 6 | **case10** replan after breakdown | Replanning with minimal changes | 1.5 min |
| 7 | **case11** Compare with LLM-alone | Why we need Z3 | 2 min |
| 8 | **case12** wrong data | Clear error messages | 0.5 min |

Use case2, case3, case7 and case9 if there is time or someone asks about those rules.

**One-line pitch to start:** "The LLM only *understands* the dispatcher's English. Z3, a formal solver, does all the *reasoning*. So every plan is guaranteed to follow every rule, and when no plan exists, Z3 proves it and shows which rules clash."

---

## The cases

### case1: Basic plan and best plan (R1, R2, R3)
**Data:** 6 normal orders (P1–P6), 3 trucks. T1 is available all day, T2 only in the morning, T3 only in the afternoon.
**Type:** `Plan the delivery.` → click **Plan (LLM + Z3)**

**Expected:**
- "Feasible plan found". Every order is assigned and no truck is over capacity.
- **Best plan:** 6/6 delivered, average departure **9:20 AM**, **2 trucks**, **3 trips**. The first valid plan departs much later (about 1:20 PM).
- "LLM translated constraints" is `[]`, because there are no special instructions.

**Say:** "Z3 first finds *a* valid plan, then optimises it by our goals in priority order: most delivered, then earliest, then fewest trucks, then fewest trips. The goals can be reordered in the box above the Plan button."

### case2: Refrigerated and oversized orders (R5)
**Data:** MILK and ICECREAM need refrigeration; SOFA is oversized. Trucks: T1 (normal), FRIDGE1 (refrigerated), BIG1 (oversized).
**Type:** `Plan the delivery.` → **Plan**

**Expected:** Feasible. MILK and ICECREAM are always on **FRIDGE1**; SOFA is always on **BIG1**. Best plan: 5/5, 9:24 AM, 3 trucks, 3 trips.

### case3: Time windows, deadlines and urgent orders (R4, R6)
**Data:**
- O1 is urgent, deadline 9AM.
- O4 is urgent, deadline 11AM.
- O3 only at 11AM.
- O2 only between 1PM and 3PM.
- O5 deadline 1PM.

**Type:** `Plan the delivery.` → **Plan**

**Expected:** Feasible. O1 goes at 9AM, O4 by 11AM, O3 at 11AM, O2 at 1PM or 3PM, and O5 by 1PM. Best plan: 5/5, 10:12 AM, 2 trucks, 4 trips.

### case4: Dispatcher instructions in plain English (R7, R8)
**Data:** orders A–E, trucks T1, T2, T3.
**Type:** `Deliver A before B. Don't put C on T2. D must not go at 9AM. E has to go on T3.` → **Plan**

**Expected:**
- Open **"LLM translated constraints"**. It shows exactly 4 rules: `PRECEDENCE A→B`, `FORBIDDEN_VEHICLE C/T2`, `FORBIDDEN_SLOT D/9AM`, `REQUIRED_VEHICLE E/T3`. Each has the English phrase it came from (`source`).
- The plan obeys all four. Best plan: 5/5, 10:12 AM, 2 trucks, 2 trips.

**Say:** "This JSON is the only thing the LLM produces. It is validated against a schema before Z3 sees it, so the LLM can't invent rules or skip one."

### case5: Impossible day, not enough capacity (R2)
**Data:** 6 orders (K1–K6), total **285 kg**, all due by 11AM. Trucks can carry only **260 kg** by then.
**Type:** `Plan the delivery.` → **Plan**

**Expected:**
- "**No valid plan exists**". Conflicting rules: R1 (every order once), R2 (capacity), R3 (availability).
- **Best partial plan:** delivers **5 of 6** orders and lists the one that must wait (K2 in our runs).

**Optional:** click **Compare with LLM-alone**. Here LLM-alone also says impossible (285 kg > 260 kg), so both agree. The difference is that Z3's answer is a *proof*.

### case6: An instruction that makes the day impossible (design-document example)
**Data:** orders A, B, C (C needs a fridge); trucks T1 and T2 (refrigerated, 11AM only).
**Type:** `B must go before C, and don't put A on T2.` → **Plan**

**Expected:**
- "No valid plan exists". The conflict includes **[USER] dispatcher instruction**, plus R1–R5.
- Best partial plan: 2 of 3, and **C** is not delivered.

**Then** change the request to `Don't put A on T2.` and click **Plan** again. Now a plan is found (A on T1 at 9AM; B and C on T2 at 11AM).

**Say:** "Why is it impossible? C can only go on T2 at 11AM. B must go *before* C, so B needs 9AM, but at 9AM only T1 runs and A already fills it. Z3 found this chain by itself and pointed at the instruction."

### case7: Fragile handling (R9)
**Rule:** a truck carrying a fragile order is at most 60% full on that trip and carries no oversized order.
**Data:**
- GLASS (40 kg) and MIRROR (20 kg) are fragile.
- SOFA (80 kg) is oversized.
- BOX1 and BOX2 are 30 kg each.
- Trucks: T1 (100 kg) at 9AM and 11AM; BIG1 (oversized, 100 kg) at 9AM.

**Type:** `Plan the delivery.` → **Plan**

**Expected:** Feasible. Loads are **T1: 60 kg / 100 kg on both trips** and BIG1 at 9AM: 80 kg. GLASS and MIRROR ride together (60 kg, exactly the 60% limit), and the boxes go on T1's other trip.

**Say:** "Adding a 30 kg box to the glass and mirror would make 90 kg, over the 60% limit. The mirror also can't ride with the sofa."

### case8: Route rules, distance and terrain (R10, R11, R14)
**Data:** orders have a distance and terrain; trucks have a maximum distance, supported terrains and a daily distance budget (scroll the tables right).
- CITY: urban only, max 20 km, 40 km per day.
- HILL: urban and hilly, max 50 km.
- LONG: urban and rural, max 100 km, only at 11AM and 1PM.

**Type:** `Plan the delivery.` → **Plan**

**Expected:** Feasible. **R2** (hilly, 35 km) is always on **HILL**; **R3** (rural, 60 km) is always on **LONG**. Best plan: 5/5, 9:24 AM, 3 trucks, 3 trips.

### case9: Route conflict, no truck can drive the terrain (R10, R11)
**Data:** like case8, but order **R2 is mountainous**, and no truck supports that.
**Type:** `Plan the delivery.` → **Plan**

**Expected:** "No valid plan exists". Conflicting rules include **[R10] maximum distance** and **[R11] terrain**. Best partial plan: 3 of 4, and **R2** is not delivered.

### case10: Replanning after a truck breaks down
**Data:** orders D1–D5, trucks T1, T2, T3.
**Step 1. Type:** `Plan the delivery.` → **Plan**. Note that **T3** carries several orders at 1PM and 3PM.
**Step 2.** In the **Replan** box on the right, type `T3 has broken down and cannot be used at 1PM or 3PM.` → click **Replan (LLM + Z3)**

**Expected:**
- A new valid plan with no T3 trips at 1PM or 3PM.
- "Changed as little as possible: **3 order(s) moved, 2 kept** their vehicle and time" (numbers from our runs). Moved orders are marked "moved from T3 @ …".
- "Translated constraints for change" shows `VEHICLE_UNAVAILABLE T3 1PM` and `T3 3PM`.

**Say:** "The original instructions still apply. Z3 then finds the plan that moves the *fewest* orders, so drivers and customers are disrupted as little as possible."

### case11: LLM + Z3 vs LLM-alone on a bigger day
**Data:** 10 orders mixing fragile, refrigerated, urgent orders, deadlines and time windows; 3 trucks.
**Type:** `Deliver D before H, don't put A on T2, and J must go on T1.` → click **Compare with LLM-alone**

**Expected:**
- **LLM + Z3 (left):** feasible plan in about 20 ms, and **Referee: VALID plan**.
- **LLM-alone (right):** "LLM-alone failed: … returned non-JSON". In every one of our 5 test runs, the model used up its whole answer allowance (3,072 tokens) "thinking" and gave no plan.
- **Plan** alone on this case: best plan 10/10, 11:00 AM, 3 trucks, 8 trips.

**Say:** "On small days the LLM alone often gets it right. Our Experiment A showed that too. But as the rules pile up, it can't keep track: here it never produces an answer at all. Z3 solves it in milliseconds, and an independent referee confirms the plan."

**If asked:** the referee is a separate plain-Python checker that knows nothing about Z3. It checks every rule on the final plan.

### case12: Wrong data in the Excel file
**Data:** this is case1's file with three mistakes: a deadline of "10AM" (not a slot), a negative weight, and a duplicated order ID.
**Action:** just upload it.

**Expected:** the app refuses the file and names each problem by row:
- `Orders row 3 (order P2): '10AM' is not a delivery time. Use one of 9AM, 11AM, 1PM, 3PM.`
- `Orders row 4 (order P3): Weight must be more than 0 (got -5).`
- `Orders: order ID 'P1' appears more than once.`

### case13: A big day, 50 orders (scaling)
**Data:** 50 orders (O01–O50, 1,805 kg in total): 5 refrigerated, 10 with deadlines, 4 urgent. 6 trucks: T1–T5 normal, plus FR1 refrigerated.
**Type:** `Deliver O05 before O12, and don't put O01 on T5.` → **Plan**, then **Compare with LLM-alone**

**Expected:**
- **Plan:** "Feasible plan found" in under 1 second. The LLM translates exactly 2 rules (`PRECEDENCE O05→O12`, `FORBIDDEN_VEHICLE O01/T5`).
- **Best plan:** takes the full **20 seconds** (wait for it). It says "Best plan found before the time limit (may not be optimal)". It delivers 50/50 and improves the first plan: average departure 11:53 AM → 11:07 AM, truck trips 22 → 18.
- **Compare:** LLM + Z3 gives **Referee: VALID plan**; LLM-alone gives no answer ("returned non-JSON"), just as in case11.

**Say:** "Finding a valid plan for 50 orders takes Z3 under a second. Finding the *best* one is a harder optimisation problem, so the app stops after 20 seconds and shows the best plan found so far, clearly labelled. LLM-alone can't handle a day this size at all."

---

## Likely questions

| Question | Short answer |
|---|---|
| What if the LLM misunderstands? | Its output is checked against a fixed schema (types, valid order and truck IDs). "LLM translated constraints" shows exactly what it understood, and every rule keeps its source phrase. Experiment C measures translation accuracy. |
| How do you know Z3's plan is right? | An independent referee (plain-Python checker) re-checks every plan. For experiments, the ground truth comes from OR-Tools and is cross-checked with Z3. |
| What does "conflicting rules" mean? | It's Z3's *UNSAT core*: a set of rules that cannot all be true together. The explainer turns it into plain English. |
| Why not just use a bigger LLM? | Even a strong model gives no guarantee. Case11 shows it failing on a 10-order day, while Z3 is exact and takes milliseconds. |
| Can it run offline? | Yes, with the Ollama provider (a local model), as tested on a teammate's MacBook. |

## If something goes wrong

- **No internet or Groq down:** open the case's `screenshots/` folder and talk through it.
- **"Connection error" or "rate limit":** wait 30 s and click again.
- **The app looks stuck:** refresh the browser page and upload the file again.
