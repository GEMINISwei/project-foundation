import { act, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { NotifyList, NotifyViewport, useNotify } from "@/shared/ui"

function Page() {
  const { notices, notifyError, notifySuccess, dismissNotice, closeNotify } = useNotify()

  return (
    <>
      {["第一則", "第二則", "第三則", "第四則"].map((message) => (
        <button key={message} onClick={() => notifyError(message)}>{`跳出${message}`}</button>
      ))}
      <button onClick={() => notifySuccess("已儲存")}>儲存</button>
      <button onClick={closeNotify}>全部收掉</button>
      <NotifyList notices={notices} onDismiss={dismissNotice} />
      <NotifyViewport />
    </>
  )
}

const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }))
const show = (...messages: string[]) => messages.forEach((message) => press(`跳出${message}`))
const wait = (ms: number) => act(() => void vi.advanceTimersByTime(ms))
const shown = () => screen.queryAllByRole("alert").map((alert) => alert.textContent)

describe("NotifyList", () => {
  beforeEach(() => void vi.useFakeTimers())
  afterEach(() => void vi.useRealTimers())

  it("連續跳出的通知同時顯示，新的排在後面", () => {
    render(<Page />)
    show("第一則", "第二則")
    expect(shown()).toEqual(["第一則", "第二則"])
  })

  it("相同的訊息再跳一次是新的一則", () => {
    render(<Page />)
    press("儲存")
    press("儲存")
    expect(shown()).toEqual(["已儲存", "已儲存"])
  })

  it("每一則各自倒數 5 秒，後來的不會提早消失", () => {
    render(<Page />)
    show("第一則")
    wait(4500)
    show("第二則")
    wait(500)
    expect(shown()).toEqual(["第二則"])
    wait(4499)
    expect(shown()).toEqual(["第二則"])
    wait(1)
    expect(shown()).toEqual([])
  })

  it("最多三則，超過時先收掉最舊的", () => {
    render(<Page />)
    show("第一則", "第二則", "第三則", "第四則")
    expect(shown()).toEqual(["第二則", "第三則", "第四則"])
  })

  it("不同來源的通知合起來也最多三則", () => {
    render(<><Page /><Page /></>)
    const [first] = screen.getAllByRole("button", { name: "跳出第一則" })
    const [, second] = screen.getAllByRole("button", { name: "跳出第二則" })
    for (const button of [first, first, second, second]) fireEvent.click(button)
    // 兩個 Page 各有一個 viewport, 同一則會畫兩次。
    expect(shown()).toHaveLength(6)
  })

  it("手動關閉只收掉那一則", () => {
    render(<Page />)
    show("第一則", "第二則")
    fireEvent.click(screen.getAllByRole("button", { name: "關閉" })[0])
    expect(shown()).toEqual(["第二則"])
  })

  it("closeNotify 收掉全部", () => {
    render(<Page />)
    show("第一則", "第二則")
    press("全部收掉")
    expect(shown()).toEqual([])
  })

  it("滑鼠停在通知上時暫停倒數，移開後從剩下的時間繼續", () => {
    render(<Page />)
    show("第一則")
    wait(3000)
    const alert = screen.getByRole("alert")
    fireEvent.pointerMove(alert, { pointerType: "mouse" })
    wait(60_000)
    expect(shown()).toEqual(["第一則"])
    fireEvent.pointerOut(alert, { pointerType: "mouse", relatedTarget: document.body })
    wait(1999)
    expect(shown()).toEqual(["第一則"])
    wait(1)
    expect(shown()).toEqual([])
  })

  it("鍵盤焦點在通知裡時也暫停倒數", () => {
    render(<Page />)
    show("第一則")
    const close = screen.getByRole("button", { name: "關閉" })
    act(() => close.focus())
    wait(60_000)
    expect(shown()).toEqual(["第一則"])
    act(() => close.blur())
    wait(5000)
    expect(shown()).toEqual([])
  })

  it("觸控點到通知不會讓它一直停在畫面上", () => {
    render(<Page />)
    show("第一則")
    fireEvent.pointerMove(screen.getByRole("alert"), { pointerType: "touch" })
    wait(5000)
    expect(shown()).toEqual([])
  })

  it("關掉滑鼠底下的那一則之後，其他的繼續倒數", () => {
    // 被移除的元素不會送出 pointerleave, 不處理的話其他通知會永遠停住。
    render(<Page />)
    show("第一則", "第二則")
    fireEvent.pointerMove(screen.getAllByRole("alert")[0], { pointerType: "mouse" })
    fireEvent.click(screen.getAllByRole("button", { name: "關閉" })[0])
    wait(5000)
    expect(shown()).toEqual([])
  })
})
