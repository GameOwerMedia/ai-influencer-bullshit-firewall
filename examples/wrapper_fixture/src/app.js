// Fictional example for the AIBF wrapper check: a thin wrapper around a provider API. Not a real project.
export async function writeEmail(topic) {
  const res = await fetch("https://api.openai.com/v1/chat/completions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      model: "gpt-4o",
      messages: [
        { role: "system", content: "You write short, polite emails." },
        { role: "user", content: topic },
      ],
    }),
  });
  return (await res.json()).choices[0].message.content;
}
