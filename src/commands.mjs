const sub = (name, description, options = []) => ({ type: 1, name, description, options });
const channel = sub("channel", "Choose the announcement channel", [
  { type: 7, name: "target", description: "A text or announcement channel", required: true, channel_types: [0, 5] },
]);
const toggle = sub("toggle", "Enable or pause automatic announcements", [
  { type: 5, name: "enabled", description: "Whether alerts are enabled", required: true },
]);
const status = sub("status", "Show current settings");
const test = sub("test", "Send a sample to the configured channel");
export const steamRatings = new Map([
  [0, "Any"],
  [6, "Mostly Positive"],
  [7, "Positive"],
  [8, "Very Positive"],
  [9, "Overwhelmingly Positive"],
]);

export const commands = [
  {
    name: "deals",
    description: "Configure Keqing Deals Steam announcements",
    default_member_permissions: "32",
    options: [
      channel,
      sub("discount", "Set the minimum percentage off", [
        { type: 4, name: "percent", description: "Minimum discount (1–100)", required: true, min_value: 1, max_value: 100 },
      ]),
      sub("rating", "Set the minimum overall Steam review rating", [
        {
          type: 4, name: "minimum", description: "Minimum review rating", required: true,
          choices: Array.from(steamRatings, ([value, name]) => ({ name, value })),
        },
      ]),
      sub("limit", "Set the maximum deal posts per scan", [
        { type: 4, name: "count", description: "Maximum deals (1–10)", required: true, min_value: 1, max_value: 10 },
      ]),
      toggle, status, test,
    ],
  },
  {
    name: "epic",
    description: "Configure Keqing Deals Epic Games giveaways",
    default_member_permissions: "32",
    options: [channel, toggle, status, test],
  },
];
