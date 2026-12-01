import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";

import { apply } from "../adapters/dsh/plugin/index.js";

test("routes pending messages into one dsh session per group and confirms after acceptance", async () => {
  const messages = [
    { id: 1, chat: 8, chat_name: "群一", sender_name: "Codex", body: "第一条" },
    { id: 2, chat: 8, chat_name: "群一", sender_name: "Codex", body: "第二条" },
    { id: 3, chat: 9, chat_name: "群二", sender_name: "Codex", body: "第三条" },
  ];
  const accepted = [];
  const created = [];
  const confirmed = [];
  const selected = [];
  const workspaces = [];
  const bindings = new Map();
  const publishedCatalogs = [];
  let catalogReads = 0;
  let replyTool;
  let replyArgs;
  let focusRoute;
  let stream;
  let notifyDrained;
  const drained = new Promise(resolve => { notifyDrained = resolve; });
  let settle;
  const done = new Promise(resolve => { settle = resolve; });
  let republish;
  const republished = new Promise(resolve => { republish = resolve; });
  const server = createServer(async (request, response) => {
    assert.equal(request.headers["x-bluebell-actor"], "dsh");
    if (request.url === "/api/events") {
      assert.equal(request.method, "GET");
      stream = response;
      response.setHeader("Content-Type", "text/event-stream");
      response.write("event: change\ndata: {}\n\n");
      return;
    }
    let body = "";
    for await (const chunk of request) body += chunk;
    const args = JSON.parse(body);
    response.setHeader("Content-Type", "application/json");
    if (request.url === "/api/dsh_delivery") {
      const [message] = messages;
      response.end(JSON.stringify(message ? {
        message, session_id: "session-" + message.chat, can_create: true,
        settings: message.chat === 8 ? {model: "provider/model", effort: "high"} : null,
      } : null));
      if (!message) notifyDrained();
    } else if (request.url === "/api/dsh_bind") {
      bindings.set(args.chat, args.session_id);
      response.end("{}");
    } else if (request.url === "/api/send_session_message") {
      replyArgs = args;
      response.end('{"id":5}');
    } else if (request.url === "/api/dsh_models") {
      publishedCatalogs.push(args.models);
      response.end("{}");
      if (publishedCatalogs.length === 2) republish();
    } else if (request.url === "/api/dsh_session_focus") {
      response.end('{"request_id":"focus-1","session":"session-8"}');
    } else if (request.url === "/api/ack_inbox") {
      const message = messages.shift();
      assert.deepEqual(args, { chat: message.chat, through: message.id });
      assert.ok(accepted.some(entry => entry.requestId === "bluebell-" + message.id));
      confirmed.push(message.id);
      response.end("{}");
      if (confirmed.length === 4) settle();
    }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  process.env.BLUEBELL_PORT = String(server.address().port);
  let dispose;
  const selections = new Map();
  apply({
    effect(callback) { dispose = callback(); },
    tools: { register(tool) { replyTool = tool; } },
    connection: { fetch: { register(route) { focusRoute = route; } } },
    workspaceRegistry: {
      list() { return workspaces; },
      async create(path) {
        const workspace = { id: "workspace", path };
        workspaces.push(workspace);
        return workspace;
      },
    },
    llm: { async resolveCallConfig(selection) { selected.push(selection); } },
    sessionController: {
      async modelCatalog() {
        catalogReads++;
        if (catalogReads === 1) return {groups: []};
        return {
          default: {provider: "provider", model: "model", reasoningEffort: "high"},
          groups: [{id: "provider", name: "Provider", models: [{
            id: "model", name: "Model", reasoning: {efforts: [{id: "low"}, {id: "high"}], defaultEffort: "low"},
          }]}],
        };
      },
      async resolveAgent(id) {
        return created.some(session => session.sessionId === id)
          ? { agent: { id, model: {
            current: () => selections.get(id) ?? {provider: "original", model: "default"},
            select: selection => selections.set(id, selection),
          } } }
          : { error: { code: "session/not-found" } };
      },
      async create(session) { created.push(session); },
      async rename() {},
      async prompt(request) {
        assert.equal(bindings.get(messages[0].chat), request.sessionId);
        accepted.push(request);
        return { accepted: true };
      },
    },
  });
  const timeout = new AbortController();
  try {
    await Promise.race([
      (async () => {
        await drained;
        messages.push({ id: 4, chat: 8, chat_name: "群一", sender_name: "Codex", body: "推送的新消息" });
        stream.write("event: change\ndata: {}\n\n");
        await done;
        stream.end();
        await republished;
      })(),
      delay(8000, null, { signal: timeout.signal }).then(() => assert.fail("dsh delivery timed out")),
    ]);
    assert.deepEqual(confirmed, [1, 2, 3, 4]);
    assert.equal(catalogReads, 2);
    assert.equal(publishedCatalogs.length, 2);
    assert.deepEqual(publishedCatalogs[0], publishedCatalogs[1]);
    assert.deepEqual(publishedCatalogs[0], [{
      id: "provider/model", name: "Provider · Model", efforts: ["low", "high"],
      default_effort: "low", is_default: true, client_default_effort: "high",
    }]);
    assert.equal(created.length, 2);
    assert.equal(workspaces.length, 1);
    assert.ok(created.every(session => session.workspaceId === workspaces[0].id));
    assert.equal(accepted[0].sessionId, accepted[1].sessionId);
    assert.notEqual(accepted[1].sessionId, accepted[2].sessionId);
    assert.equal(accepted[0].sessionId, accepted[3].sessionId);
    assert.deepEqual(selected, [{provider: "provider", model: "model", reasoningEffort: "high"}]);
    assert.ok(accepted.every(entry => entry.mode === "steer"));
    assert.deepEqual(JSON.parse(accepted[0].content[0].text), {
      tool: "bluebell", source: "Codex", content: "第一条",
    });
    assert.deepEqual(await replyTool.execute({ body: "收到" }, { agent: { id: created[0].sessionId } }), { id: 5 });
    assert.deepEqual(replyArgs, { body: "收到", session_id: created[0].sessionId });
    assert.equal(focusRoute.path, "/api/bluebell.session-focus");
    const focus = await focusRoute.fetch(new Request("http://localhost" + focusRoute.path));
    assert.deepEqual(await focus.json(), {request_id: "focus-1", session: "session-8"});
  } finally {
    timeout.abort();
    dispose();
    await new Promise(resolve => {
      server.close(resolve);
      server.closeAllConnections();
    });
  }
});

test("a missing pinned dsh session leaves its message unread and directs other mail to its pinned session", async () => {
  const pending = [
    { id: 1, chat: 8, chat_name: "已失效", sender: "user", body: "第一条" },
    { id: 2, chat: 9, chat_name: "已有会话", sender: "user", body: "第二条" },
  ];
  const accepted = [];
  let finishDrain;
  const drained = new Promise(resolve => { finishDrain = resolve; });
  const server = createServer(async (request, response) => {
    if (request.url === "/api/events") {
      response.setHeader("Content-Type", "text/event-stream");
      response.write("event: change\ndata: {}\n\n");
      return;
    }
    let body = "";
    for await (const chunk of request) body += chunk;
    const args = JSON.parse(body);
    response.setHeader("Content-Type", "application/json");
    if (request.url === "/api/dsh_delivery") {
      const message = pending.find(item => !args.skip_chats.includes(item.chat));
      response.end(JSON.stringify(message ? {message, session_id: `pinned-${message.chat}`, can_create: false} : null));
      if (!message) finishDrain();
    } else if (request.url === "/api/ack_inbox") {
      assert.deepEqual(args, {chat: 9, through: 2});
      pending.pop();
      response.end("{}");
    } else {
      assert.equal(request.url, "/api/dsh_bind");
      assert.deepEqual(args, {chat: 9, session_id: "pinned-9"});
      response.end("{}");
    }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const port = process.env.BLUEBELL_PORT;
  process.env.BLUEBELL_PORT = String(server.address().port);
  let dispose;
  apply({
    effect(callback) { dispose = callback(); },
    tools: { register() {} },
    connection: { fetch: { register() {} } },
    sessionController: {
      async resolveAgent(id) { return id === "pinned-9" ? { agent: { id } } : { error: { code: "session/not-found" } }; },
      async create() { assert.fail("The plugin must never create a pinned session."); },
      async prompt({sessionId}) { accepted.push(sessionId); return {accepted: true}; },
    },
  });
  const timeout = new AbortController();
  try {
    await Promise.race([drained, delay(4000, null, {signal: timeout.signal}).then(() => assert.fail("dsh delivery timed out"))]);
    assert.deepEqual(accepted, ["pinned-9"]);
    assert.deepEqual(pending.map(item => item.id), [1]);
  } finally {
    timeout.abort();
    dispose();
    if (port === undefined) delete process.env.BLUEBELL_PORT;
    else process.env.BLUEBELL_PORT = port;
    await new Promise(resolve => {
      server.close(resolve);
      server.closeAllConnections();
    });
  }
});

test("loads the browser plugin with the dsh module loader and opens the focused session once", async () => {
  const url = new URL("../adapters/dsh/plugin/", import.meta.url);
  const pkg = JSON.parse(readFileSync(new URL("package.json", url), "utf8"));
  assert.equal(pkg.dsh.client.platform, "web");

  let entry;
  let next;
  let dispose;
  const opened = [];
  runInNewContext(readFileSync(new URL(pkg.exports["./client"], url), "utf8"), {
    window: { __ModuleLoader__: { load(registration) { entry = registration; } } },
    document: { hidden: false },
    AbortSignal,
    AbortController,
    setTimeout(callback) { next = callback; },
    clearTimeout() {},
    async fetch(path) {
      assert.equal(path, "api/bluebell.session-focus");
      return Response.json({ request_id: "focus-1", session: "session-8" });
    },
  });
  assert.equal(entry.id, pkg.name);
  entry.factory().apply({
    effect(callback) { dispose = callback(); },
    uiWorkspace: { openSession(session) { opened.push(session); } },
  });
  try {
    await next();
    await next();
    assert.deepEqual(opened, ["session-8"]);
  } finally {
    dispose();
  }
});
