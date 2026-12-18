import { useEffect, useId } from "react";
import type { ReactNode } from "react";
import { X } from "lucide-react";

/**
 * 站点统一弹窗。
 *
 * 布局约定（P3-6）：
 * - 面板是定高上限的 flex 列：头部/底部 `flex: 0 0 auto`，主体 `flex: 1 1 auto; min-height: 0; overflow-y: auto`。
 * - 这样内容超出时只有主体滚动，底部操作区永远完整可见，不会被裁掉或盖住最后一项。
 * - 主体自带底部安全间距，滚到底时最后一项与 footer 之间留白，不贴边。
 */
export function Modal({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  wide = false,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  subtitle?: string;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  const titleId = useId();

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;
  return (
    <div
      className="modal-overlay"
      onMouseDown={(event) => {
        // 只有点在遮罩本身（而不是面板内部）才关闭，避免拖选文字时误关。
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className={`modal-panel ${wide ? "modal-wide" : ""}`}
        onMouseDown={(event) => event.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        <div className="modal-head">
          <div className="modal-head-text">
            <h2 id={titleId}>{title}</h2>
            {subtitle && <p>{subtitle}</p>}
          </div>
          <button className="icon-button" onClick={onClose} aria-label="关闭" type="button">
            <X size={18} />
          </button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-footer">{footer}</div>}
      </div>
    </div>
  );
}
