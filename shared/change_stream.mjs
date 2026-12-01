export async function* changes(url, actor, signal) {
  const response = await fetch(url, {
    headers: { Accept: "text/event-stream", "X-Bluebell-Actor": actor },
    redirect: "error",
    signal,
  });
  if (!response.ok) {
    throw new Error(`Bluebell events HTTP ${response.status}`);
  }
  if (!response.headers.get("content-type")?.startsWith("text/event-stream") || !response.body) {
    throw new Error("Bluebell 未返回更新事件流。");
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += value;
      let end;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const event = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        if (event.startsWith("event: change\n")) yield;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}
