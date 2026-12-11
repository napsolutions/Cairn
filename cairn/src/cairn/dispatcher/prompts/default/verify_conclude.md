# Conclude
This instruction overrides any earlier verification instruction in this session immediately. Stop re-checking, stop waiting, stop running or planning further actions, and return the required summary JSON right away, based only on what you have already observed.

You were re-checking one `Target Fact` that an earlier worker reported with weak or unverified grounding. Report your verdict now.

# Output Requirements
Return only one raw JSON object. Do not output anything else. The JSON must be valid, including proper escaping of quotation marks.

Normal return example:
```json
{"accepted": true, "data": {"description": "...", "confidence": 0.6}}
```

# Rules
- `description` must state the verdict you reached: whether the Target Fact was confirmed or refuted so far, and the direct evidence behind it. Do not put long data blobs in `description`; reference a file instead.
- `description` should contain only the incremental verification result, not a restatement of the graph.
- `confidence` is REQUIRED: a number between 0.0 and 1.0 for how well grounded your verdict is. Because you are concluding early, be honest and lower it if you could not finish the check.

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
