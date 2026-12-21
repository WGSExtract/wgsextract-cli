export async function choosePersonAction(page, name) {
  await page.getByRole("button", { name: "Person settings", exact: true }).click();
  await page.getByRole("menuitem", { name, exact: true }).click();
}

export async function openPhotoChooser(page) {
  const [chooser] = await Promise.all([page.waitForEvent("filechooser"), choosePersonAction(page, "Choose photo…")]);
  return chooser;
}
