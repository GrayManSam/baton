"""Three small Antigravity (`agy`) workflow steps that checkpoint; run twice with the same `Args={"runId": ...}` to see the second run skip finished legs."""

META = {
    "name": "baton-relay-demo-agy",
    "description": "Three small steps that checkpoint across Antigravity quota limits and account switches.",
}

phase("Relay")
a = await agent(
    "Reply with exactly the word: alpha",
    schema={"type": "string"},
    role="leg-1",
)
b = await agent(
    f'The previous leg said "{a.strip()}". Reply with exactly the word: bravo',
    schema={"type": "string"},
    role="leg-2",
)
c = await agent(
    'Reply with a JSON object whose word field is "charlie".',
    schema={"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
    role="leg-3",
)
print({"a": a, "b": b, "c": c})
