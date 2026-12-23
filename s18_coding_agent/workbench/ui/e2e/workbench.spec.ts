import { test, expect } from "@playwright/test";
import { readFileSync } from "node:fs";

function token() {
  if (process.env.WORKBENCH_TOKEN) return process.env.WORKBENCH_TOKEN;
  const contents = readFileSync(
    new URL("../../.env", import.meta.url),
    "utf-8",
  );
  const value = contents.match(/^WORKBENCH_TOKEN=(.*)$/m)?.[1]?.trim() || "";
  return value.replace(/^['"]|['"]$/g, "");
}

test("访问口令、工作台、设置与文件面板可用", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "连接你的工作台" }),
  ).toBeVisible();
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await expect(page.getByRole("button", { name: "新建会话" })).toBeVisible();
  await page.getByRole("button", { name: "设置与服务状态" }).click();
  await expect(
    page.getByRole("heading", { name: "设置与服务状态" }),
  ).toBeVisible();
  await expect(
    page.getByText("deepseek-flash", { exact: true }).last(),
  ).toBeVisible();
  await page.getByRole("button", { name: "关闭窗口" }).click();
  await page.getByRole("button", { name: "文件", exact: true }).click();
  await expect(page.getByLabel("搜索文件")).toBeVisible();
  await page.screenshot({
    path: "../.data/screenshots/workbench-desktop.png",
    fullPage: true,
  });
  expect(errors).toEqual([]);
});

test("移动端登录布局不会横向溢出", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "连接你的工作台" }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "../.data/screenshots/workbench-mobile-login.png",
    fullPage: true,
  });
});

test("真实界面提交、审批与补丁展示", async ({ page }) => {
  test.skip(
    process.env.WORKBENCH_UI_LIVE_SMOKE !== "true",
    "显式启用才会产生真实模型用量",
  );
  test.setTimeout(120_000);
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await page.getByRole("button", { name: "示例 Python 仓库" }).click();
  await page.getByRole("button", { name: "新建会话" }).click();
  await page
    .getByLabel("任务描述")
    .fill(
      "只创建 UI_SMOKE.txt，内容为 UI_SMOKE_OK。然后仅执行 python -m pytest -q，报告真实测试结果。不修改其他文件。",
    );
  await page.getByRole("button", { name: "提交任务" }).click();
  const approval = page.locator(".approval-card");
  let tested = false;
  for (let step = 0; step < 10; step++) {
    await page.waitForFunction(
      () =>
        document.querySelector(".approval-card") ||
        ["已完成", "执行失败", "已取消", "尚未完成"].includes(
          document.querySelector(".run-status")?.textContent?.trim() || "",
        ),
      null,
      { timeout: 60_000 },
    );
    if ((await approval.count()) === 0) break;
    const id = await approval.getAttribute("data-approval-id");
    const command = (await approval.locator("pre").innerText()).trim();
    const testCommand = [
      "python -m pytest -q",
      "python3 -m pytest -q",
      "pytest -q",
    ].includes(command);
    const readCommand = [
      "pwd",
      "ls -la",
      "git status --porcelain",
      "pwd && ls -la && git status --porcelain",
    ].includes(command);
    await approval
      .getByRole("button", {
        name: testCommand || readCommand ? "批准执行" : "拒绝",
        exact: true,
      })
      .click();
    await expect(page.locator(`[data-approval-id="${id}"]`)).toHaveCount(0);
    tested ||= testCommand;
  }
  await expect(page.locator(".run-status")).toHaveText("已完成", {
    timeout: 60_000,
  });
  expect(tested).toBe(true);
  await page
    .locator(".inspector-tabs")
    .getByRole("button", { name: "变更" })
    .click();
  await expect(page.locator(".diff-view")).toContainText("UI_SMOKE_OK");
  await page.screenshot({
    path: "../.data/screenshots/workbench-live-smoke.png",
    fullPage: true,
  });
});
