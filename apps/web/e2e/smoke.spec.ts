import { expect, Page, test } from "@playwright/test";

const PASSWORD = "shoppilot-demo"; // synthetic demo accounts from scripts/seed.py

async function login(page: Page, email: string) {
  await page.goto("/login");
  await page.getByPlaceholder("email").fill(email);
  await page.getByPlaceholder("mật khẩu").fill(PASSWORD);
  await page.getByRole("button", { name: "Đăng nhập" }).click();
  await expect(page.getByRole("heading", { name: "Chọn cửa hàng" })).toBeVisible();
}

test("operator logs in, sees synced orders and only permitted sections", async ({ page }) => {
  await login(page, "operator@shopa.example.com");
  await page.getByRole("link", { name: "Shop An Nhiên" }).click();
  await expect(page.getByRole("heading", { name: "Đơn hàng" })).toBeVisible();
  await expect(page.locator("table tbody tr").first()).toBeVisible();
  const nav = page.locator("nav.side");
  await expect(nav.getByRole("link", { name: "Bản nháp chờ duyệt" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "Nhật ký kiểm toán" })).toHaveCount(0); // operator lacks audit:read
});

test("owner sees pending AI drafts and verifies the audit chain", async ({ page }) => {
  await login(page, "owner@shopa.example.com");
  await page.getByRole("link", { name: "Shop An Nhiên" }).click();
  await page.locator("nav.side").getByRole("link", { name: "Bản nháp chờ duyệt" }).click();
  await expect(page.getByRole("heading", { name: "Bản nháp chờ duyệt" })).toBeVisible();
  await page.locator("nav.side").getByRole("link", { name: "Nhật ký kiểm toán" }).click();
  await page.getByRole("button", { name: "Kiểm tra chuỗi hash" }).click();
  await expect(page.getByText('"ok":true')).toBeVisible();
});

test("user of shop B cannot open shop A's pages", async ({ page, request }) => {
  await login(page, "owner@shopa.example.com");
  const shopA = new URL(await page.getByRole("link", { name: "Shop An Nhiên" }).evaluate((a) => (a as HTMLAnchorElement).href)).pathname.split("/")[2];
  await page.context().clearCookies();
  await login(page, "owner@shopb.example.com");
  await page.goto(`/s/${shopA}/orders`);
  await expect(page.locator("p.err")).toBeVisible(); // API refused (403) — no data rendered
  await expect(page.locator("table")).toHaveCount(0);
});
