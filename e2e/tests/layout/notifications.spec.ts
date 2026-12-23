import { expect, type Locator } from "@playwright/test"
import { admin, test } from "../support"

async function edges(locator: Locator) {
  const box = await locator.boundingBox()
  if (!box) throw new Error("元素不在畫面上")
  return { top: box.y, bottom: box.y + box.height, right: box.x + box.width }
}

// 位置與推移方向只寫在 CSS, 元件測試 (jsdom) 看不到版面。
test("通知在桌面右下角往上推，在手機上方往下推且不蓋住對話框", { tag: "@mobile" }, async ({ page, isMobile }) => {
  await page.goto("/admin/users")
  if (isMobile) {
    await page.locator("header").getByRole("button", { name: "操作選單" }).click()
    await page.getByRole("menuitem", { name: "新增使用者" }).click()
  } else {
    await page.getByRole("button", { name: "新增使用者" }).click()
  }

  // 帳號已經存在: 每送出一次就跳一則失敗通知, 對話框留著。
  const dialog = page.getByRole("dialog")
  await dialog.getByLabel("暱稱").fill("E2E 重複的帳號")
  await dialog.getByLabel("帳號").fill(admin.username)
  await dialog.getByLabel("密碼").fill("e2e-password-duplicate")
  const submit = dialog.getByRole("button", { name: "建立", exact: true })
  const notices = page.getByRole("alert").filter({ has: page.getByRole("button", { name: "關閉" }) })
  await submit.click()
  await expect(notices).toHaveCount(1)
  await submit.click()
  await expect(notices).toHaveCount(2)
  // 滑鼠停在上面就不會倒數, 下面量位置時通知不會消失。
  if (!isMobile) await notices.last().hover()

  const viewport = page.viewportSize()
  if (!viewport) throw new Error("沒有 viewport")
  if (isMobile) {
    await expect.poll(async () => (await edges(notices.first())).top - (await edges(notices.last())).bottom).toBeGreaterThan(0)
    expect((await edges(notices.first())).bottom).toBeLessThanOrEqual((await edges(dialog)).top)
  } else {
    await expect.poll(async () => (await edges(notices.last())).top - (await edges(notices.first())).bottom).toBeGreaterThan(0)
    const last = await edges(notices.last())
    expect(viewport.height - last.bottom).toBeLessThan(40)
    expect(viewport.width - last.right).toBeLessThan(40)
  }
})
