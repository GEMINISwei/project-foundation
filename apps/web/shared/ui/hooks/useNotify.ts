"use client"

import { useCallback, useRef, useState } from "react"

type Severity = "success" | "error" | "info" | "warning"

export type NotifyState = {
  open: boolean
  message: string
  severity?: Severity
}

export type Notice = { id: number; message: string; severity: Severity }

/**
 * 通知訊息的狀態容器。全站唯一一份 —— `(protected)` 與 `(public)` 都用這個。
 *
 * - `notices`: 還沒關掉的每一則, 交給 `NotifyList` 顯示。
 * - `notify`: 只有最近一則, 給自己畫訊息的地方用 (登入頁的錯誤橫幅)。
 *
 * 回傳的函式都用 `useCallback` 包起來 (setState 本身是穩定的, 所以依賴為空陣列):
 * 這樣呼叫端把它們放進 `useEffect` 的依賴陣列時不會每次 render 都重跑。
 * 少了這一層, 呼叫端就得靠 eslint-disable 去繞過 exhaustive-deps, 那只是把問題藏起來。
 */
export function useNotify() {
  const [notify, setNotify] = useState<NotifyState>({ open: false, message: "" })
  const [notices, setNotices] = useState<Notice[]>([])
  const nextId = useRef(0)

  const push = useCallback((message: string, severity: Severity) => {
    const id = nextId.current++
    setNotify({ open: true, message, severity })
    setNotices((prev) => [...prev, { id, message, severity }])
  }, [])

  const notifyError = useCallback((message: string) => push(message, "error"), [push])
  const notifySuccess = useCallback((message: string) => push(message, "success"), [push])
  const notifyInfo = useCallback((message: string) => push(message, "info"), [push])

  const dismissNotice = useCallback((id: number) => {
    setNotices((prev) => prev.filter((notice) => notice.id !== id))
  }, [])

  const closeNotify = useCallback(() => {
    setNotify((prev) => ({ ...prev, open: false }))
    setNotices([])
  }, [])

  return { notify, notices, notifyError, notifySuccess, notifyInfo, dismissNotice, closeNotify }
}
