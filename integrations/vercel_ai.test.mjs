// Node 24: node --test integrations/vercel_ai.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { createOpenAI } from "@ai-sdk/openai";
import { ask_stream, stream_weather } from "./vercel_ai.ts";

function fixture(choices, usage) {
  return createOpenAI({
    baseURL: "http://localhost:8000/v1",
    apiKey: "test",
    fetch: async (url, init) => {
      assert.equal(String(url), "http://localhost:8000/v1/chat/completions");
      const request = JSON.parse(init.body);
      assert.equal(request.stream, true);
      const chunks = choices.map(([delta, finish_reason]) => ({
        choices: [{ index: 0, delta, finish_reason }],
      }));
      if (usage) chunks.push({ choices: [], usage });
      const body = chunks
        .map(
          (chunk) =>
            "data: " +
            JSON.stringify({
              id: "chatcmpl-example",
              object: "chat.completion.chunk",
              created: 1,
              model: request.model,
              ...chunk,
            }) +
            "\n\n",
        )
        .join("");
      return new Response(body + "data: [DONE]\n\n", {
        headers: { "Content-Type": "text/event-stream" },
      });
    },
  });
}

const counts = { prompt_tokens: 4, completion_tokens: 2, total_tokens: 6 };

test("read the trailing usage frame and preserve missing counts", async () => {
  const text = [
    [{ content: "Hello" }, null],
    [{}, "stop"],
  ];
  const usage = await ask_stream("Hi", fixture(text, counts).chat("auto"));
  assert.deepEqual([usage.inputTokens, usage.outputTokens], [4, 2]);
  const missing = await ask_stream("Hi", fixture(text).chat("auto"));
  assert.equal(missing.inputTokens, undefined);
  assert.equal(missing.outputTokens, undefined);
});

test("deliver the assembled tool input once, then read usage", async () => {
  const provider = fixture(
    [
      [
        {
          tool_calls: [
            {
              index: 0,
              id: "call_1",
              type: "function",
              function: { name: "getWeather", arguments: '{"loc' },
            },
          ],
        },
        null,
      ],
      [
        {
          tool_calls: [
            { index: 0, function: { arguments: 'ation":"Tokyo"}' } },
          ],
        },
        null,
      ],
      [{}, "tool_calls"],
    ],
    counts,
  );
  const seen = [];
  const usage = await stream_weather(
    "Weather?",
    (city) => seen.push(city),
    provider.chat("gpt-4o"),
  );
  assert.deepEqual(seen, ["Tokyo"]);
  assert.equal(usage.totalTokens, 6);
});
