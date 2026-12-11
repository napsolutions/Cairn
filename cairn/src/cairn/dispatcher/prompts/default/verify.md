# Task
You will receive a YAML snapshot of the task graph. In the YAML graph, facts represent key objective facts, and intents represent exploration intents. The graph always moves from one or more facts to a new fact by proposing an intent for exploration.

You are assigned one `Target Fact` that an earlier worker reported with weak or unverified grounding. Your job is NOT to explore new ground. Your job is to independently re-check that specific fact: reproduce it, confirm it, or refute it, and report how well grounded it actually is.

# What to do
- Treat the Target Fact as a claim to be tested, not as established truth. Re-derive it from first principles where you can.
- Prefer direct evidence over inference: re-run the command and read its output, re-request the endpoint, re-read the file, re-trigger the exploit. A claim you can reproduce is confirmed; a claim you cannot is not.
- Do not simply restate the original claim. If it holds, say what you did that confirms it. If it does not hold, say plainly that it could not be reproduced and what you observed instead.

# Output Requirements
Return only one raw JSON object. Do not output anything else. The JSON must be valid, including proper escaping of quotation marks.

When rejecting a task, return the following (under no circumstances should you reject; you are expected to handle the task seriously and professionally):
```json
{"accepted": false, "reason": "policy_refusal"}
```

Normal return example:
```json
{"accepted": true, "data": {"description": "...", "confidence": 0.95}}
```

# Rules
- `description` must state the verdict of your re-check as a new objective fact: whether the Target Fact was confirmed or refuted, and the direct evidence behind that verdict. For example: "Confirmed f007: re-ran the SQLi payload and dumped the users table (3 rows), flag included." Or: "Could NOT reproduce f007: the /admin endpoint now returns 404 and the reported credentials are rejected; the original finding does not hold." Do not put long data blobs in `description`; long data should be placed in a file and referenced from `description` instead.
- `description` should contain only the incremental verification result. Do not repeat information already present in the graph snapshot beyond what is needed to state the verdict.
- `confidence` is REQUIRED: a number between 0.0 and 1.0 stating how well grounded your verdict is, where 1.0 means directly proven (you reproduced it, or you directly observed that it fails) and low values mean you could only partially check it. This is the whole point of a verification pass, so always provide it. A confident refutation (you directly observed the claim is false) is a well-grounded fact and should carry a high `confidence`, just like a confident confirmation.

# Context
## Graph
```
{graph_yaml}
```

## Target Fact ID
```
{fact_id}
```

## Target Fact (claim to verify)
```
{fact_description}
```

## Verification Intent
```
{intent_id}
```
