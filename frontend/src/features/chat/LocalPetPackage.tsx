import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { studioPath } from "@/shared/api/client";
import {
  localPetOwnerKey, localPetStorage, PET_FORMS, validateLocalPetFolder, type LocalPetPack,
} from "@/shared/avatar/localPetPack";
import chatStyles from "./ChatPage.module.css";
import styles from "./Companion.module.css";

export interface LocalPetPackageState {
  pack: LocalPetPack | null;
  paused: boolean;
  controls(status: string | null, notice?: string): ReactNode;
}

export function LocalPetPackage({
  account,
  children,
}: {
  account: string | null;
  children: (state: LocalPetPackageState) => ReactNode;
}) {
  const [pack, setPack] = useState<LocalPetPack | null>(null);
  const [ownerKey, setOwnerKey] = useState("");
  const [paused, setPaused] = useState(false);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const scope = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!account) return;
    const controller = new AbortController();
    scope.current = controller;
    const { signal } = controller;
    void (async () => {
      try {
        const key = await localPetOwnerKey(studioPath("/"), account);
        const installed = await localPetStorage(key, signal);
        if (signal.aborted) return;
        setPack(installed);
        setOwnerKey(key);
      } catch {
        if (!signal.aborted) setMessage("此浏览器无法读取本机角色包。");
      }
    })();
    return () => controller.abort();
  }, [account]);

  const changePack = async (files: File[] | null) => {
    const signal = scope.current?.signal;
    if (!ownerKey || !signal || busy) return;
    setBusy(true);
    setMessage("");
    try {
      const next = files ? await validateLocalPetFolder(files, signal) : null;
      await localPetStorage(ownerKey, signal, next);
      if (!signal.aborted) {
        setPack(next);
        setPaused(false);
      }
    } catch (error) {
      if (!signal.aborted) setMessage(error instanceof Error ? error.message : "本机角色包操作失败。");
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  };

  return children({
    pack,
    paused,
    controls: (status, notice) => (
      <div className={styles.localPetControls}>
        <button type="button" onClick={() => setOpen(true)} aria-haspopup="dialog" title={status ?? notice}>
          {status ? "角色包 · 静态" : "角色包"}
        </button>
        {notice && <LocalPetNotice key={notice} text={notice} />}
        {open && (
          <LocalPetPackageDialog
            pack={pack}
            paused={paused}
            canInstall={Boolean(ownerKey)}
            busy={busy}
            message={message || status || notice || null}
            onPause={() => setPaused((value) => !value)}
            onChange={(files) => void changePack(files)}
            onClose={() => setOpen(false)}
            accountBound={Boolean(account)}
          />
        )}
      </div>
    ),
  });
}

function LocalPetNotice({ text }: { text: string }) {
  const [dismissed, setDismissed] = useState(false);
  if (dismissed) return null;
  return (
    <div className={styles.localPetNotice}>
      <span role="status">{text}</span>
      <button type="button" aria-label="关闭基础皮肤提示" onClick={() => setDismissed(true)}>×</button>
    </div>
  );
}

function LocalPetPackageDialog({
  pack, paused, canInstall, busy, message, onPause, onChange, onClose, accountBound,
}: {
  pack: LocalPetPack | null;
  paused: boolean;
  canInstall: boolean;
  busy: boolean;
  message: string | null;
  onPause: () => void;
  onChange: (files: File[] | null) => void;
  onClose: () => void;
  accountBound: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [previews, setPreviews] = useState<{ pack: LocalPetPack; urls: string[] } | null>(null);
  const fileInput = useCallback((input: HTMLInputElement | null) => {
    input?.setAttribute("webkitdirectory", "");
  }, []);

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) {
      if (typeof element.showModal === "function") element.showModal();
      else element.setAttribute("open", "");
    }
  }, []);

  useEffect(() => {
    if (!pack) return;
    const urls = PET_FORMS.map((form) => URL.createObjectURL(pack[form]["01.png"]));
    setPreviews({ pack, urls });
    return () => urls.forEach((url) => URL.revokeObjectURL(url));
  }, [pack]);

  return (
    <dialog
      ref={dialog}
      className={chatStyles.callDialog}
      aria-labelledby="local-pet-package-title"
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      onClose={(event) => { if (!event.currentTarget.open) onClose(); }}
    >
      <h2 id="local-pet-package-title">本机角色包</h2>
      <p>选择含 q/png 和 mature/png 的目录。每组仅含 01.png 至 06.png。图片仅保存在此浏览器。</p>
      {!accountBound && <p>当前没有可区分的号主账号，暂时无法安装。</p>}
      {message && <p role="status">{message}</p>}
      {previews && previews.pack === pack && (
        <div className={styles.localPetPreviews}>
          {previews.urls.map((url, index) => (
            <figure key={PET_FORMS[index]}>
              <img src={url} alt={index === 0 ? "Q 版素材预览" : "成女版素材预览"} />
              <figcaption>{index === 0 ? "Q 版" : "成女版"}</figcaption>
            </figure>
          ))}
        </div>
      )}
      <label>
        选择角色包目录
        <input
          type="file"
          ref={fileInput}
          multiple
          disabled={!canInstall || busy}
          onChange={(event) => {
            const files = Array.from(event.currentTarget.files ?? []);
            event.currentTarget.value = "";
            if (files.length) onChange(files);
          }}
        />
      </label>
      <div className="actions">
        {pack && (
          <>
            <button type="button" onClick={onPause}>{paused ? "恢复动态" : "暂停动态"}</button>
            <button type="button" disabled={busy} onClick={() => {
              if (window.confirm("从此浏览器移除本机角色包？")) onChange(null);
            }}>移除角色包</button>
          </>
        )}
        <button type="button" onClick={onClose}>关闭</button>
      </div>
    </dialog>
  );
}
