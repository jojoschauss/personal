# Voice Fallback

A Home Assistant conversation agent that tries a list of agents in order and
uses the first answer that is not an error. Built for the Schauss house so the
Assist voice assistant keeps working when Google Gemini says "high demand".

- An agent counts as failed when it errors, returns an error answer, or takes
  longer than the timeout (default 12 s).
- The backup starts a fresh conversation, so it never inherits a half-written turn.
- The entity's attributes show which agent answered last and why the others failed.

Install: copy `custom_components/voice_fallback` into Home Assistant's
`config/custom_components`, restart, then Settings > Devices & services >
Add integration > Voice Fallback, and pick the agents in order.
Then pick the Voice Fallback agent as the conversation agent of the "Ai" assistant.
