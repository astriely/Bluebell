window.__ModuleLoader__.load({
  id: "bluebell-dsh-inbox",
  factory: () => ({
    inject: ["uiWorkspace"],
    apply(ctx) {
      ctx.effect(() => {
        const lifetime = new AbortController();
        let timer;
        let seen;
        async function follow() {
          try {
            if (!document.hidden) {
              const response = await fetch("api/bluebell.session-focus", {
                cache: "no-store", signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(2500)]),
              });
              if (response.ok) {
                const focus = await response.json();
                if (focus?.request_id && focus.request_id !== seen) {
                  ctx.uiWorkspace.openSession(focus.session);
                  seen = focus.request_id;
                }
              }
            }
          } catch {
            // The next check also covers a Bluebell service restart.
          } finally {
            if (!lifetime.signal.aborted) timer = setTimeout(follow, 1500);
          }
        }
        timer = setTimeout(follow, 0);
        return () => {
          clearTimeout(timer);
          lifetime.abort();
        };
      });
    },
  }),
});
