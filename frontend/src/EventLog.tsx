import { useEffect, useState } from "react";
import { api } from "./api";

const labels = {
  pending: "В очереди",
  processed: "Обработано",
  dead: "Попытки исчерпаны",
};
type Row = {
  id: string;
  event_key: string;
  state: keyof typeof labels;
  attempts: number;
  available_at: string;
};
type Page = { items: Row[]; next_cursor: string | null };
export function EventLog({
  operator,
  integrations,
}: {
  operator: boolean;
  integrations: { id: string; name: string }[];
}) {
  const [selected, select] = useState("");
  const id = selected || integrations[0]?.id;
  const [state, filter] = useState("");
  const [stack, setStack] = useState<string[]>([]);
  const [version, refresh] = useState(0);
  const [page, setPage] = useState<Page>();
  const [error, fail] = useState("");
  const [busy, lock] = useState(false);
  const path = "/api/v1/integrations/" + id + "/events";
  const cursor = stack[stack.length - 1];
  useEffect(() => {
    if (!id) return;
    const c = new AbortController();
    setPage(undefined);
    fail("");
    const params = new URLSearchParams({ limit: "10" });
    if (state) params.set("state", state);
    if (cursor) params.set("cursor", cursor);
    api<Page>(path + "?" + params, { signal: c.signal })
      .then((p) => {
        if (!c.signal.aborted) setPage(p);
      })
      .catch((e) => {
        if (!c.signal.aborted) fail(e.message);
      });
    return () => c.abort();
  }, [id, path, cursor, state, version]);
  async function replay(row: Row) {
    if (!confirm("Вернуть событие " + row.event_key + " в очередь?")) return;
    lock(true);
    try {
      await api(path + "/" + row.id + "/replay", { method: "POST" });
      setStack([]);
      filter("pending");
      refresh((v) => v + 1);
    } catch (e) {
      fail(e instanceof Error ? e.message : "Не удалось повторить");
    } finally {
      lock(false);
    }
  }
  if (!id) return <p>Пока нет подключённых интеграций.</p>;
  return (
    <section className="panel padded journal">
      <div className="journal-tools">
        <label>
          Интеграция
          <select
            disabled={busy}
            value={id}
            onChange={(e) => {
              select(e.target.value);
              setStack([]);
            }}
          >
            {integrations.map((i) => (
              <option key={i.id} value={i.id}>
                {i.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Состояние
          <select
            disabled={busy}
            value={state}
            onChange={(e) => {
              filter(e.target.value);
              setStack([]);
            }}
          >
            <option value="">Все события</option>
            {Object.entries(labels).map(([v, l]) => (
              <option value={v} key={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <button
          className="secondary"
          disabled={busy}
          onClick={() => refresh((v) => v + 1)}
        >
          Обновить журнал
        </button>
      </div>
      {error && <p role="alert">{error}</p>}
      <p role="status">
        {page
          ? page.items.length
            ? "Страница " +
              (stack.length + 1) +
              " · Событий на странице: " +
              page.items.length
            : "По этому фильтру событий нет"
          : !error
            ? "Загрузка…"
            : ""}
      </p>
      {page?.items.map((r) => (
        <details key={r.id}>
          <summary>
            <strong>{r.event_key}</strong>
            <span data-state={r.state}>{labels[r.state]}</span>
          </summary>
          <p>ID · {r.id}</p>
          <p>Попыток · {r.attempts}</p>
          <p>Доступно с {new Date(r.available_at).toLocaleString("ru-RU")}</p>
          {operator && r.state === "dead" && (
            <button
              className="primary"
              disabled={busy}
              onClick={() => replay(r)}
            >
              Вернуть в очередь
            </button>
          )}
        </details>
      ))}
      <div className="journal-tools">
        <button
          className="secondary"
          disabled={busy || !stack.length}
          onClick={() => setStack(stack.slice(0, -1))}
        >
          Назад
        </button>
        <button
          className="secondary"
          disabled={busy || !page?.next_cursor}
          onClick={() =>
            page?.next_cursor && setStack([...stack, page.next_cursor])
          }
        >
          Дальше
        </button>
      </div>
    </section>
  );
}
