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

test("自动识别实时预览，可切回手动模式，不提交任务", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  const mode = page.getByLabel("任务模式");
  const prompt = page.getByLabel("任务描述");
  const preview = page.locator(".intent-preview");
  await expect(mode).toHaveValue("auto");
  await prompt.fill("服务偶发超时卡住");
  await expect(preview).toContainText("本地向量");
  await prompt.fill("先排查错误，再修复并跑测试");
  await expect(preview).toContainText(
    "核对故障证据与根因 → 实施明确要求的变更 → 执行验证",
  );
  await prompt.fill("继续上次的任务");
  await expect(preview).toContainText("上下文指代");
  await prompt.fill("请修复登录问题");
  await expect(preview).toContainText("编程任务");
  await prompt.fill("请修复登录问题，先只给方案");
  await expect(preview).toContainText("只读分析");
  await prompt.fill("审查当前变更");
  await expect(preview).toContainText("审查变更");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(preview).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await mode.selectOption("read");
  await expect(preview).toHaveCount(0);
  await expect(prompt).toHaveValue("审查当前变更");
});

test("团队协作完成只读调查和独立复核", async ({ page }) => {
  test.skip(
    process.env.WORKBENCH_TEAM_DEMO !== "1",
    "仅在独立的离线示例环境运行",
  );
  const settings = await page.request.get("/api/settings", {
    headers: { Authorization: "Bearer " + token() },
  });
  expect((await settings.json()).demo).toBe(true);
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await page.getByRole("button", { name: "示例 Python 仓库" }).click();
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByLabel("任务模式").selectOption("team");
  await page.getByLabel("任务描述").fill("分析加法函数与现有测试，只读");
  await expect(page.locator(".intent-preview")).toContainText("双路调查");
  await page.getByRole("button", { name: "提交任务" }).click();
  await expect(page.locator(".run-status")).toHaveText("已完成", {
    timeout: 20000,
  });
  const panel = page.getByLabel("团队进度");
  await expect(panel).toContainText("已核对");
  await expect(panel.locator("div")).toHaveCount(4);
  await page.reload();
  await expect(panel).toContainText("test_calculator.py");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(panel).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

test("自适应协作展示计划与项目技能", async ({ page }) => {
  test.skip(
    process.env.WORKBENCH_TEAM_DEMO !== "1",
    "仅在独立的离线示例环境运行",
  );
  const settings = await page.request.get("/api/settings", {
    headers: { Authorization: "Bearer " + token() },
  });
  expect((await settings.json()).demo).toBe(true);
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await page.getByRole("button", { name: "示例 Python 仓库" }).click();
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByLabel("任务模式").selectOption("adaptive");
  await page.getByLabel("任务描述").fill("分析加法函数与现有测试，只读");
  await expect(page.locator(".intent-preview")).toContainText("动态调查");
  await page.getByRole("button", { name: "提交任务" }).click();
  await expect(page.locator(".run-status")).toHaveText("已完成", {
    timeout: 20000,
  });
  const panel = page.getByLabel("团队进度");
  await expect(panel).toContainText("已核对");
  await expect(panel.locator("div")).toHaveCount(4);
  await page.reload();
  await expect(page.getByLabel("动态计划")).toContainText("首次规划");
  await expect(page.getByLabel("动态计划")).toContainText("确认回归用例");
  await page.getByText("项目技能", { exact: false }).click();
  await expect(page.locator(".project-guides")).toContainText("不同会话");
  await expect(panel).toContainText("test_calculator.py");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(panel).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});

test("自适应协作跨会话审核、启用和撤销项目技能", async ({ page }) => {
  test.skip(
    process.env.WORKBENCH_SKILL_DEMO !== "1",
    "仅在临时离线测试仓库执行",
  );
  test.setTimeout(90000);
  const settings = await page.request.get("/api/settings", {
    headers: { Authorization: "Bearer " + token() },
  });
  expect((await settings.json()).demo).toBe(true);
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await page.getByRole("button", { name: "示例 Python 仓库" }).click();
  const guides = page.locator(".project-guides");
  for (let round = 1; round <= 3; round++) {
    await page.getByRole("button", { name: "新建会话" }).click();
    await page.getByLabel("任务模式").selectOption("adaptive");
    await page.getByLabel("任务描述").fill("新增工作台说明并运行测试");
    await page.getByRole("button", { name: "提交任务" }).click();
    await expect(page.locator(".approval-card")).toContainText(
      "python -m pytest -q",
      { timeout: 15000 },
    );
    await page.getByRole("button", { name: "批准执行" }).click();
    await expect(page.locator(".run-status")).toHaveText("已完成", {
      timeout: 20000,
    });
    if (round === 2) {
      await expect(guides).toContainText("有待审核流程");
      await guides.locator("summary").click();
      await guides.getByText("批准启用").click();
      await expect(guides).toContainText("已启用");
      await guides.locator("summary").click();
    }
  }
  await expect(page.getByLabel("动态计划")).toContainText("可复用技能");
  await guides.locator("summary").click();
  await guides.getByText("撤销技能").click();
  await expect(guides).toContainText("已撤销");
  await page.reload();
  await expect(guides).toContainText("已撤销");
  const evidence = page.getByLabel("共享调查依据", { exact: true });
  await evidence.locator("summary").click();
  await expect(evidence).toContainText("test_calculator.py");
  await page.getByRole("button", { name: "从执行前恢复到独立会话" }).click();
  await expect(
    page.getByRole("button", { name: /恢复 · / }).first(),
  ).toBeVisible();
});

test("自适应并行改码核对两份补丁与模型路由", async ({ page }) => {
  test.skip(process.env.WORKBENCH_SKILL_DEMO !== "1", "仅用于独立离线演示仓库");
  const settings = await page.request.get("/api/settings", {
    headers: { Authorization: "Bearer " + token() },
  });
  expect((await settings.json()).demo).toBe(true);
  await page.goto("/");
  await page.getByLabel("工作台访问口令", { exact: true }).fill(token());
  await page.getByRole("button", { name: "连接工作空间" }).click();
  await page.getByRole("button", { name: "示例 Python 仓库" }).click();
  await page.getByRole("button", { name: "新建会话" }).click();
  await page.getByLabel("任务模式").selectOption("adaptive");
  await page.getByLabel("双文件并行改码").check();
  await page.getByLabel("仅用本会话记忆").check();
  await page.getByLabel("编辑文件 1").fill("calculator.py");
  await page.getByLabel("编辑文件 2").fill("test_calculator.py");
  await page.getByLabel("任务描述").fill("修改两个文件的注释并运行测试");
  await page.getByRole("button", { name: "提交任务" }).click();
  const approval = page.locator(".approval-card");
  await expect(approval).toContainText("test_calculator.py", {
    timeout: 12000,
  });
  await expect(approval).toContainText("a/calculator.py");
  await approval.getByText("批准执行").click();
  await expect(approval).toContainText("python -m pytest -q", {
    timeout: 12000,
  });
  await approval.getByText("批准执行").click();
  await expect(page.locator(".run-status")).toHaveText("已完成", {
    timeout: 15000,
  });
  const panel = page.getByLabel("模型与记忆");
  await panel.locator("summary").click();
  await expect(panel).toContainText("仅本会话");
  await expect(panel).toContainText("并行编辑二");
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
});
