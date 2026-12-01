import { realpathSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout as delay } from "node:timers/promises";

import { changes } from "../../../shared/change_stream.mjs";

export const name = "bluebell-inbox";
export const inject = ["sessionController", "workspaceRegistry", "tools", "llm", "connection"];

const root = resolve(dirname(realpathSync(fileURLToPath(import.meta.url))), "../../..");

async function readModels(controller) {
  const {groups, default: selection} = await controller.modelCatalog();
  const models = groups.flatMap(group => group.models.map(model => {
    const entry = {
      id: group.id + "/" + model.id, name: group.name + " · " + model.name,
      efforts: model.reasoning?.efforts?.map(effort => effort.id) ?? [],
      default_effort: model.reasoning?.defaultEffort ?? null,
    };
    if (group.id === selection?.provider && model.id === selection.model) {
      entry.is_default = true;
      entry.client_default_effort = selection.reasoningEffort ?? entry.default_effort;
    }
    return entry;
  }));
  if (!models.length) throw new Error("DeepSeek Harness 尚未返回可用模型。");
  return models;
}

async function deliver(ctx, request, { message, session_id: sessionId, can_create: canCreate, settings }, signal) {
  const controller = ctx.sessionController;
  let found = await controller.resolveAgent(sessionId);
  if (found.error) {
    if (!canCreate || found.error.code !== "session/not-found") throw found.error;
    const workspace = ctx.workspaceRegistry.list().find(entry => entry.path === root)
      ?? await ctx.workspaceRegistry.create(root, "Bluebell");
    await controller.create({ sessionId, workspaceId: workspace.id }, signal);
    await controller.rename({ sessionId, title: "Bluebell · " + message.chat_name }, signal);
  }
  signal.throwIfAborted();
  await request("dsh_bind", { chat: message.chat, session_id: sessionId });
  if (settings) {
    if (!found.agent) found = await controller.resolveAgent(sessionId);
    if (found.error) throw found.error;
    const model = found.agent.model;
    const current = model.current() ?? (await controller.modelCatalog()).default;
    const reset = !settings.model && !settings.effort;
    const route = reset ? (await controller.modelCatalog()).default : current;
    const slash = settings.model?.indexOf("/") ?? -1;
    const effort = reset ? route.reasoningEffort : settings.effort;
    const selected = {
      provider: slash > 0 ? settings.model.slice(0, slash) : route.provider,
      model: slash > 0 ? settings.model.slice(slash + 1) : settings.model || route.model,
      ...(effort ? { reasoningEffort: effort } : {}),
    };
    if (current.provider !== selected.provider || current.model !== selected.model ||
        current.reasoningEffort !== selected.reasoningEffort) {
      await ctx.llm.resolveCallConfig(selected);
      model.select(selected);
    }
  }
  const content = JSON.stringify({ tool: "bluebell", source: message.sender ?? message.sender_name, content: message.body });
  const result = await controller.prompt({
    sessionId,
    requestId: "bluebell-" + message.id,
    mode: "steer",
    content: [{ type: "text", text: content }],
  }, signal);
  if (!result.accepted) throw new Error("dsh 尚未接受 Bluebell 来信。");
  await request("ack_inbox", { chat: message.chat, through: message.id });
}

export function apply(ctx) {
  const port = Number(process.env.BLUEBELL_PORT || 8765);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("BLUEBELL_PORT 须为有效的本机端口。");
  }
  const base = "http://127.0.0.1:" + port;
  const lifetime = new AbortController();
  let timer;
  let previousError;
  let startupCatalog;

  async function request(action, args, signal = lifetime.signal) {
    const response = await fetch(base + "/api/" + action, {
      method: "POST",
      redirect: "error",
      headers: { "X-Bluebell-Actor": "dsh", "Content-Type": "application/json" },
      body: JSON.stringify(args),
      signal: AbortSignal.any([lifetime.signal, signal, AbortSignal.timeout(5000)]),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error ?? `Bluebell ${action} HTTP ${response.status}`);
    return result;
  }

  ctx.connection.fetch.register({
    path: "/api/bluebell.session-focus",
    methods: ["GET"],
    requestBody: "buffered",
    async fetch(input) {
      try {
        return Response.json(await request("dsh_session_focus", {}, input.signal));
      } catch {
        return Response.json(null, {status: 503});
      }
    },
  });

  ctx.tools.register({
    name: "bluebell_reply",
      description: "Send text to the Bluebell group bound to this dsh session. Set mention to reply to a specific sender. "
      + "The plugin automatically acknowledges incoming messages.",
    parameters: {
      type: "object",
      properties: { body: { type: "string" }, request_id: { type: "string" }, mention: { type: "string" } },
      required: ["body"],
      additionalProperties: false,
    },
    output: {
      schema: { type: "object", properties: { id: { type: "integer" } }, required: ["id"] },
      render: (_args, result) => [{ type: "text", text: JSON.stringify(result) }],
    },
    execute(args, exec) {
      const session_id = exec.agent?.id;
      if (!session_id) throw new Error("无法识别当前 dsh 会话。");
      return request("send_session_message", { ...args, session_id }, exec.signal);
    },
  });

  async function publishModels() {
    for (let attempt = 1; !lifetime.signal.aborted; attempt++) {
      try {
        startupCatalog ??= readModels(ctx.sessionController).catch(error => {
          startupCatalog = undefined;
          throw error;
        });
        await request("dsh_models", {models: await startupCatalog});
        return;
      } catch (error) {
        if (attempt === 3) throw error;
        await delay(1000, undefined, {signal: lifetime.signal});
      }
    }
  }

  async function followInbox() {
    let publishCatalog = true;
    try {
      for await (const _ of changes(base + "/api/events", "dsh", lifetime.signal)) {
        if (publishCatalog && ctx.sessionController.modelCatalog) {
          publishCatalog = false;
          publishModels().catch(error => {
            if (!lifetime.signal.aborted) console.warn("[Bluebell] 无法同步模型列表", error.message);
          });
        }
        const skipped = [];
        let deliveryError;
        while (!lifetime.signal.aborted) {
          const delivery = await request("dsh_delivery", {skip_chats: skipped});
          if (!delivery) break;
          try {
            await deliver(ctx, request, delivery, lifetime.signal);
          } catch (error) {
            if (lifetime.signal.aborted) return;
            skipped.push(delivery.message.chat);
            deliveryError ??= error;
          }
        }
        if (deliveryError) throw deliveryError;
        previousError = undefined;
      }
    } catch (error) {
      if (lifetime.signal.aborted) return;
      const description = error.code || error.message;
      if (description !== previousError) {
        console.warn("[Bluebell]", description);
        previousError = description;
      }
    } finally {
      if (!lifetime.signal.aborted) timer = setTimeout(followInbox, 1500);
    }
  }

  ctx.effect(() => {
    timer = setTimeout(followInbox, 0);
    return () => {
      clearTimeout(timer);
      lifetime.abort();
    };
  });
}
