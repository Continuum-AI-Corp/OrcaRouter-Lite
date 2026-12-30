// Server-side example. npm install ai@6 @ai-sdk/openai@3 zod@4
// Set ORCA_API_KEY to the key issued by Lite.
import { createOpenAI } from "@ai-sdk/openai";
import { generateText, streamText, tool } from "ai";
import { z } from "zod";

export const orca = createOpenAI({
  baseURL: "http://localhost:8000/v1",
  apiKey: process.env.ORCA_API_KEY ?? "",
});

// Select Chat Completions explicitly. The default provider uses Responses.
export async function ask(prompt: string) {
  const { text } = await generateText({ model: orca.chat("auto"), prompt });
  return text;
}

// Lite requests usage from the provider. Consume the stream first so the
// trailing usage frame is read. A provider may omit counts entirely.
// const { inputTokens, outputTokens } = await ask_stream("Explain recursion");
// if (inputTokens != null && outputTokens != null) {
//   console.log({ inputTokens, outputTokens });
// }
export async function ask_stream(prompt: string, model = orca.chat("auto")) {
  const result = streamText({ model, prompt });
  for await (const text of result.textStream) process.stdout.write(text);
  return await result.usage;
}

// One model step. Surface a validated tool request to the application without
// executing it. Pick a tool-capable model configured on your router.
// const usage = await stream_weather("Weather in Tokyo?", city => console.log(city));
export async function stream_weather(
  prompt: string,
  onLocation: (location: string) => void,
  model = orca.chat("gpt-4o"),
) {
  const result = streamText({
    model,
    prompt,
    tools: {
      getWeather: tool({
        description: "Get the weather for a city",
        inputSchema: z.object({ location: z.string().min(1) }),
      }),
    },
  });
  for await (const part of result.fullStream) {
    if (part.type === "error") throw part.error;
    if (part.type === "text-delta") process.stdout.write(part.text);
    if (
      part.type === "tool-call" &&
      !part.dynamic &&
      !part.invalid &&
      part.toolName === "getWeather"
    ) {
      onLocation(part.input.location);
    }
  }
  return await result.usage;
}

export const haiku = orca.chat("claude-3-5-haiku-latest");
export const sonnet = orca.chat("claude-3-5-sonnet-latest");
export const gpt4o = orca.chat("gpt-4o");
