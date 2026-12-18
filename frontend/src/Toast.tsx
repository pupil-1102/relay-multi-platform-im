import { createContext, useCallback, useContext, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { CheckCircle2, Info, X, XCircle } from "lucide-react";

type ToastTone = "success" | "error" | "info";

interface Toast {
  id: number;
  message: string;
  tone: ToastTone;
}

interface ToastContextValue {
  push: (message: string, tone?: ToastTone) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

/**
 * 同一时刻只保留一条「文案 + 语气」完全相同的 toast。
 *
 * 之前每次 push 都无条件追加：一次网络抖动里多个事件（例如 WebSocket 重连后
 * 补发、或者双击按钮）会叠出两条一模一样的提示，看起来像「成功了两次」。
 * 这里按当前可见列表做同步去重；用 ref 镜像列表，保证同一 tick 里的两次
 * push 也能看到第一次的结果（仅依赖 state 更新函数做不到）。
 */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toastsRef = useRef<Toast[]>([]);
  const seqRef = useRef(0);

  const commit = useCallback((next: Toast[]) => {
    toastsRef.current = next;
    setToasts(next);
  }, []);

  const dismiss = useCallback(
    (id: number) => {
      commit(toastsRef.current.filter((toast) => toast.id !== id));
    },
    [commit],
  );

  const push = useCallback(
    (message: string, tone: ToastTone = "info") => {
      const text = message.trim();
      if (!text) return;
      if (toastsRef.current.some((toast) => toast.message === text && toast.tone === tone)) return;
      const id = ++seqRef.current;
      commit([...toastsRef.current, { id, message: text, tone }]);
      window.setTimeout(() => dismiss(id), 4200);
    },
    [commit, dismiss],
  );

  const value = useMemo(() => ({ push }), [push]);

  return (
    <ToastContext.Provider value={value}>
      {children}
      <div className="toast-stack" aria-live="polite">
        {toasts.map((toast) => (
          <div key={toast.id} className={`toast toast-${toast.tone}`} role="status">
            <span className="toast-icon">
              {toast.tone === "success" ? (
                <CheckCircle2 size={17} />
              ) : toast.tone === "error" ? (
                <XCircle size={17} />
              ) : (
                <Info size={17} />
              )}
            </span>
            <span>{toast.message}</span>
            <button
              className="toast-close"
              onClick={() => dismiss(toast.id)}
              aria-label="关闭提示"
            >
              <X size={14} />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ToastContextValue {
  const value = useContext(ToastContext);
  if (!value) throw new Error("useToast must be used inside ToastProvider");
  return value;
}
