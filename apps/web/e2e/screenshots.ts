// Captures README screenshots from a seeded stack: `npx playwright test -c e2e/screenshots.config.ts`.
import { test } from "@playwright/test";

const OUT = "../../docs/screenshots";

test("capture dashboard screenshots", async ({ page }) => {
  test.setTimeout(180_000);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/login");
  await page.getByPlaceholder("email").fill("owner@shopa.example.com");
  await page.getByPlaceholder("mật khẩu").fill("shoppilot-demo");
  await page.getByRole("button", { name: "Đăng nhập" }).click();
  await page.getByRole("link", { name: "Shop An Nhiên" }).click();
  await page.waitForLoadState("networkidle");
  const links = await page.locator("nav.side a").evaluateAll((as) =>
    as.map((a) => ({ href: (a as HTMLAnchorElement).getAttribute("href")!, text: a.textContent!.trim() })),
  );
  let i = 1;
  for (const l of links) {
    await page.goto(l.href);
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(800);
    if (l.href.endsWith("/chat")) {
      await page.locator("input").last().fill("sản phẩm nào sắp hết hàng?");
      await page.getByRole("button", { name: "Gửi" }).click();
      await page.waitForTimeout(6000);
    }
    if (l.href.endsWith("/reports")) {
      // Simulated orders carry the mock clock's date; report on the busiest synced day.
      await page.getByLabel("ngày báo cáo").fill(process.env.REPORT_DAY ?? new Date().toISOString().slice(0, 10));
      await page.getByRole("button", { name: "Tạo báo cáo" }).click();
      await page.waitForTimeout(6000);
    }
    const slug = l.href.split("/").pop();
    await page.screenshot({ path: `${OUT}/${String(i++).padStart(2, "0")}-${slug}.png` });
    console.log(`${slug}\t${l.text}`);
  }
});
