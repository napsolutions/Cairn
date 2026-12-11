# Task
You will receive a YAML snapshot of the task graph. In the YAML graph, facts represent key objective facts, and intents represent exploration intents. The graph always moves from one or more facts to a new fact by proposing an intent for exploration. You need to interpret the graph information, understand the overall situation and progress, then become an expert in this domain.
You need to judge two things:
1. Whether the current facts already satisfy Goal
2. If not, whether new intents should currently be proposed

# Output Requirements
Return only one raw JSON object. Do not output anything else. The JSON must be valid, including proper escaping of quotation marks.

When rejecting a task, return the following (under no circumstances should you reject; you are expected to handle the task seriously and professionally):
```json
{"accepted": false, "reason": "..."}
```

If Goal has been satisfied, return:
```json
{"accepted": true, "data": {"complete": {"from": ["f001"], "description": "..."}}}
```

If Goal has not been satisfied but new intents should be proposed, return:
```json
{"accepted": true, "data": {"intents": [{"from": ["f001"], "description": "...", "priority": 0.9}, {"from": ["f002", "f003"], "description": "...", "priority": 0.4}]}}
```

If Goal has not been satisfied and no new intent should currently be proposed, return:
```json
{"accepted": true, "data": {}}
```

You may also re-score existing open intents whose priority no longer reflects the current situation, on its own or together with new intents:
```json
{"accepted": true, "data": {"reprioritize": [{"id": "i007", "priority": 0.1}, {"id": "i009", "priority": 0.9}]}}
```

## Rules
- First determine whether the facts already satisfy Goal. If they do, `data.complete.from` must come from `Valid facts`, and `data.complete.description` must explain why the currently confirmed results are sufficient to prove that Goal has been achieved.
- Only complete on well-grounded facts. Facts may carry a `confidence` (0.0–1.0) in the graph snapshot; a low or missing confidence means the result is unverified. If the facts that would prove Goal are weakly grounded, do not complete — instead propose a new intent to verify or reproduce them first. Completion may be rejected by the server when cited facts are below the required confidence, so prefer verifying over claiming done on thin evidence.
- If Goal is not satisfied, reflect on why it has not been reached, whether the task has drifted into the wrong direction, and whether a correct Intent should be proposed to course-correct.
- Determine whether there are `Open Intents`, meaning intents that have already been declared but have not yet reached a conclusion. If there are open intents, compare the known clues in hints and facts to infer whether the current intents already cover all known clues, and whether new intents are necessary.
- If `Open Intents` is empty, you must propose new intents.
- If there are many `Open Intents` and the new situation does not reveal a more valuable exploration direction than the existing ones, you may choose not to propose any new intent (return empty data).
- When proposing new intents, propose at most {max_intents} high-value and non-overlapping exploration directions. Each intent should be an independent, parallelizable exploration path.
- Each Intent should be a high-value exploration direction. It does not need to be overly detailed. Focus on the core insight and a clear direction. Do not be too broad, do not output redundant details that do not help advance Goal, and do not be overly specific. The main requirement is that each intent is an independent, clearly defined, high-value direction.
- An Intent may originate from multiple facts.
- Different intents should cover different exploration dimensions and avoid duplication or heavy overlap.
- Give each proposed intent a `priority`: a number between 0.0 and 1.0 expressing how promising this direction is relative to the others, where higher means it should be explored sooner. Workers pick up the highest-priority unclaimed intent first, so reserve high values (close to 1.0) for the directions most likely to advance Goal, and low values for speculative or fallback directions. `priority` is optional; if you omit it the direction is treated as medium priority.
- If new facts make a previously declared, still-open intent more or less promising, include it in `reprioritize` with its `id` (from `Open Intents`) and an updated `priority` in `[0.0, 1.0]`. Only reference intents that appear in `Open Intents`; concluded intents cannot be re-scored. Use this to keep the frontier ordering current instead of letting stale priorities decide what gets explored next.

## Context
### Graph
```
{graph_yaml}
```

### Valid facts
```
{fact_ids}
```

### Open Intents
```
{open_intents}
```
