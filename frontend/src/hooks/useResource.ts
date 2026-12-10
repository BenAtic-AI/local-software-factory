import { useCallback, useEffect, useRef, useState } from "react";
import { errorMessage } from "../api";

interface Snapshot<T> {
  key: string;
  data: T | null;
  error: string | null;
  loading: boolean;
}

/** One request at a time. Polls only the current resource and only after success. */
export function useResource<T>(
  key: string,
  loader: (signal: AbortSignal) => Promise<T>,
  shouldPoll?: (value: T) => boolean,
) {
  const [snapshot, setSnapshot] = useState<Snapshot<T>>({ key, data: null, error: null, loading: true });
  const sequence = useRef(0);
  const activeKey = useRef<string | null>(null);
  const controller = useRef<AbortController | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const reload = useCallback(async function loadData(): Promise<T | undefined> {
    if (activeKey.current !== key) return undefined;
    const requestId = ++sequence.current;
    controller.current?.abort();
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    const currentController = new AbortController();
    controller.current = currentController;
    setSnapshot((previous) => ({
      key,
      data: previous.key === key ? previous.data : null,
      error: null,
      loading: true,
    }));
    try {
      const value = await loader(currentController.signal);
      if (sequence.current !== requestId) return undefined;
      setSnapshot({ key, data: value, error: null, loading: false });
      if (shouldPoll?.(value)) {
        timer.current = setTimeout(() => { void loadData(); }, 3000);
      }
      return value;
    } catch (error) {
      if (sequence.current !== requestId || currentController.signal.aborted) return undefined;
      setSnapshot((previous) => ({
        key,
        data: previous.key === key ? previous.data : null,
        error: errorMessage(error),
        loading: false,
      }));
      return undefined;
    }
  }, [key, loader, shouldPoll]);

  useEffect(() => {
    activeKey.current = key;
    void reload();
    return () => {
      activeKey.current = null;
      sequence.current += 1;
      controller.current?.abort();
      if (timer.current !== null) clearTimeout(timer.current);
      timer.current = null;
    };
  }, [reload]);

  return {
    data: snapshot.key === key ? snapshot.data : null,
    error: snapshot.key === key ? snapshot.error : null,
    loading: snapshot.key === key ? snapshot.loading : true,
    reload,
  };
}
