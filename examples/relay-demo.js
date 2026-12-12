export const meta = {
  name: 'baton-relay-demo',
  description: 'Three small steps that checkpoint; run twice with the same runId to see the second run skip them',
  phases: [{ title: 'Relay' }],
}

phase('Relay')
const a = await agent('Reply with exactly the word: alpha', { label: 'leg-1' })
const b = await agent(`The previous leg said "${String(a).trim()}". Reply with exactly the word: bravo`, { label: 'leg-2' })
const c = await agent('Reply with a JSON object whose word field is "charlie".', {
  label: 'leg-3',
  schema: { type: 'object', properties: { word: { type: 'string' } }, required: ['word'] },
})
return { a, b, c }
