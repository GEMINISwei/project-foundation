"use client"

import { useRouter } from "next/navigation"
import { useNotify } from "./useNotify"

export function useListFeedback(onSuccessCleanup?: () => void) {
  const router = useRouter()
  const { notify, notices, notifyError, notifySuccess, notifyInfo, dismissNotice } = useNotify()

  function handleSuccess(message: string) {
    onSuccessCleanup?.()
    notifySuccess(message)
    router.refresh()
  }

  function handleError(message: string) {
    notifyError(message)
  }

  return {
    notify, notices, dismissNotice,
    handleSuccess, handleError, notifySuccess, notifyError, notifyInfo,
  }
}
