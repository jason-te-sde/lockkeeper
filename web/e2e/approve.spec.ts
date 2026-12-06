import { expect, test, type Page } from "@playwright/test";

async function signIn(page: Page, username: string) {
  await page.goto("/login");
  await page.getByLabel("Username").fill(username);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "New request" })).toBeVisible();
}

test("a request is proposed, approved, carried out and rated", async ({ page }) => {
  await signIn(page, "dana");

  await page.getByLabel("What should change in Jira?").fill("raise the priority of WEB-3");
  await page.getByRole("button", { name: "Send request" }).click();

  const card = page.getByRole("region", { name: "Proposed changes" });
  await expect(card).toBeVisible();
  await expect(card.getByRole("row", { name: /priority/ })).toBeVisible();
  await expect(card.getByText("Highest")).toBeVisible();

  await card.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(page.getByTestId("lifecycle")).toHaveText("notified", { timeout: 30_000 });

  await page.getByLabel("Score").selectOption("5");
  await page.getByRole("button", { name: "Send feedback" }).click();
  await expect(page.getByTestId("lifecycle")).toHaveText("feedback_collected");

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();

  await signIn(page, "lee");
  await expect(page.getByTestId("inbox-count")).toHaveText("0");
});
