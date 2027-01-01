/*
 * Draws the money trail of a case as an SVG, left to right.
 * Each box is one account. Boxes of the same bank share a labelled frame.
 * Arrows carry the amount; frozen money is green.
 *
 * Steps: build accounts -> place them in columns -> place them in rows -> draw.
 */
const MAP = {
  nodeWidth: 160,
  nodeHeight: 64,
  columnGap: 172,
  // Space for one arrow label, so that labels of neighbouring arrows never overlap.
  arrowSpacing: 46,
  labelWidth: 104,
  framePadding: 10,
  frameTitle: 26,
  frameGap: 18,
  nodeGap: 12,
  // Money that goes back to an earlier column gets its own lane below the map.
  laneHeight: 32,
  margin: 4,
};

/* ---------- Accounts ---------- */

/** The server may hide an account of another bank by sending null. */
const accountKey = (account, bank) => account ?? `hidden:${bank}`;

function buildAccounts(trail) {
  const accounts = new Map();
  // An account first seen as a sender is a start of the trail.
  const getAccount = (id, bank, isStart) => {
    const key = accountKey(id, bank);
    if (!accounts.has(key)) {
      accounts.set(key, {
        key, bank, isStart, label: id ?? "Hidden account",
        incoming: [], outgoing: [], received: 0, sent: 0, frozen: 0,
      });
    }
    return accounts.get(key);
  };

  const byTime = [...trail].sort((a, b) => String(a.at).localeCompare(String(b.at)));
  for (const item of byTime) {
    const from = getAccount(item.from_account, item.from_bank, true);
    const to = getAccount(item.to_account, item.to_bank, false);
    const arrow = { from, to, amount: Number(item.amount), frozen: Number(item.frozen_amount ?? 0) };
    from.outgoing.push(arrow);
    from.sent += arrow.amount;
    to.incoming.push(arrow);
    to.received += arrow.amount;
    to.frozen += arrow.frozen;
  }
  return [...accounts.values()];
}

/* ---------- Columns and rows ---------- */

/**
 * Column = longest way from an account that sent money before it received any.
 * `path` stops endless loops when money comes back to an account.
 */
function assignColumns(accounts) {
  const visit = (account, column, path) => {
    if (path.includes(account) || account.column >= column) return;
    account.column = column;
    for (const { to } of account.outgoing) visit(to, column + 1, [...path, account]);
  };
  for (const account of accounts) {
    if (account.isStart) visit(account, 0, []);
  }
}

/** Arrows that point backwards are drawn in lanes below the map, not between the columns. */
const isReturn = (arrow) => arrow.to.column <= arrow.from.column;
const isForward = (arrow) => !isReturn(arrow);

const sum = (numbers) => numbers.reduce((total, n) => total + n, 0);

const average = (numbers) => (numbers.length ? sum(numbers) / numbers.length : 0);

const banksOf = (accounts) =>
  [...new Set(accounts.map((account) => account.bank))]
    .map((bank) => ({ bank, members: accounts.filter((account) => account.bank === bank) }));

/** Accounts of one column, grouped by bank and kept close to where their money came from. */
function groupByBank(accounts) {
  const sourceHeight = (account) =>
    average(account.incoming.filter(isForward).map(({ from }) => from.y));
  return banksOf(accounts)
    .map(({ bank, members }) => ({
      bank,
      members: members.sort((a, b) => sourceHeight(a) - sourceHeight(b)),
      order: average(members.map(sourceHeight)),
    }))
    .sort((a, b) => a.order - b.order);
}

const accountHeight = ({ incoming, outgoing }) =>
  Math.max(MAP.nodeHeight, ...[incoming, outgoing].map((arrows) => arrows.filter(isForward).length * MAP.arrowSpacing));

const frameHeight = (members) =>
  MAP.frameTitle + sum(members.map(accountHeight)) + (members.length - 1) * MAP.nodeGap + MAP.framePadding;

/** Sets x, y and height on every account; returns the bank frames and the full size. */
function layOut(accounts) {
  const columns = [];
  for (const account of accounts) (columns[account.column] ??= []).push(account);

  const columnHeight = (column) => {
    const banks = banksOf(column);
    return sum(banks.map(({ members }) => frameHeight(members))) + (banks.length - 1) * MAP.frameGap;
  };
  const height = Math.max(...columns.map(columnHeight)) + 2 * MAP.margin;

  const left = MAP.margin + MAP.framePadding;

  const frames = [];
  columns.forEach((column, index) => {
    const x = left + index * (MAP.nodeWidth + MAP.columnGap);
    let y = (height - columnHeight(column)) / 2;
    for (const { bank, members } of groupByBank(column)) {
      frames.push({
        bank, x: x - MAP.framePadding, y,
        width: MAP.nodeWidth + 2 * MAP.framePadding, height: frameHeight(members),
      });
      let accountY = y + MAP.frameTitle;
      for (const account of members) {
        Object.assign(account, { x, y: accountY, height: accountHeight(account) });
        accountY += account.height + MAP.nodeGap;
      }
      y += frameHeight(members) + MAP.frameGap;
    }
  });

  const width = left + columns.length * (MAP.nodeWidth + MAP.columnGap) - MAP.columnGap + MAP.framePadding + MAP.margin;
  return { frames, width, height };
}

/** Spreads the arrow ends over the side of each box, ordered so that arrows cross less. */
function placeArrowEnds(accounts) {
  const spread = (account, arrows, otherEnd, property) => {
    arrows
      .sort((a, b) => otherEnd(a).y - otherEnd(b).y)
      .forEach((arrow, index) => {
        arrow[property] = account.y + (account.height * (index + 0.5)) / arrows.length;
      });
  };
  for (const account of accounts) {
    spread(account, account.outgoing.filter(isForward), (arrow) => arrow.to, "startY");
    spread(account, account.incoming.filter(isForward), (arrow) => arrow.from, "endY");
  }
}

/* ---------- Drawing ---------- */

/** Uses textContent, never innerHTML, because account names come from outside. */
function svg(tag, attributes = {}, text) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  if (text !== undefined) element.textContent = text;
  return element;
}

function drawFrame(frame, ownBank) {
  const isOwn = frame.bank === ownBank;
  const group = svg("g");
  group.append(
    svg("rect", {
      x: frame.x, y: frame.y, width: frame.width, height: frame.height, rx: 8,
      fill: isOwn ? "var(--color-action-tint)" : "var(--color-page)",
      stroke: isOwn ? "var(--color-action)" : "var(--color-line)",
    }),
    svg("text", {
      x: frame.x + MAP.framePadding, y: frame.y + 18, "font-size": 13, "font-weight": 600,
      fill: isOwn ? "var(--color-action-dark)" : "var(--color-muted)",
    }, bankName(frame.bank) + (isOwn ? " (you)" : ""))
  );
  return group;
}

function drawAccount(account) {
  const { x, y, height, frozen, received, sent } = account;
  const middle = y + height / 2;
  const group = svg("g");
  group.append(
    svg("title", {}, `${account.label}, ${bankName(account.bank)}`),
    svg("rect", {
      x, y, width: MAP.nodeWidth, height, rx: 6,
      fill: "white", stroke: frozen ? "var(--color-frozen)" : "var(--color-line)", "stroke-width": frozen ? 2 : 1,
    }),
    svg("text", { x: x + 12, y: middle - (frozen ? 11 : 4), "font-size": 15, "font-weight": 600, fill: "var(--color-ink)" },
      account.label),
    svg("text", { x: x + 12, y: middle + (frozen ? 6 : 15), "font-size": 13, fill: "var(--color-muted)" },
      account.isStart ? `Sent ${formatMoney(sent)}` : `Received ${formatMoney(received)}`)
  );
  if (frozen) {
    group.append(
      svg("text", { x: x + 12, y: middle + 23, "font-size": 13, "font-weight": 600, fill: "var(--color-frozen)" },
        `Frozen ${formatMoney(frozen)}`)
    );
  }
  return group;
}

const arrowColor = (arrow) => (arrow.frozen ? "var(--color-frozen)" : "#7d8aa3");

/** The white outline keeps the text readable where it crosses a line. */
const arrowLabel = (x, y, anchor, text, fill = "var(--color-ink)") =>
  svg("text", {
    x, y, "text-anchor": anchor, "font-size": 13, "font-weight": 600, fill,
    stroke: "white", "stroke-width": 4, "paint-order": "stroke", "stroke-linejoin": "round",
  }, text);

function drawArrow(arrow, thickness) {
  const startX = arrow.from.x + MAP.nodeWidth;
  const endX = arrow.to.x;
  const flatX = endX - MAP.labelWidth - 6;
  const bend = Math.max(36, (flatX - startX) / 2);
  const color = arrowColor(arrow);

  const group = svg("g");
  group.append(
    svg("path", {
      d: `M ${startX} ${arrow.startY} C ${startX + bend} ${arrow.startY}, ${flatX - bend} ${arrow.endY}, ${flatX} ${arrow.endY} L ${endX - 9} ${arrow.endY}`,
      fill: "none", stroke: color, "stroke-width": thickness,
    }),
    svg("path", { d: `M ${endX - 1} ${arrow.endY} l -11 -6 v 12 z`, fill: color }),
    arrowLabel(endX - 16, arrow.endY - 7, "end", formatMoney(arrow.amount))
  );
  if (arrow.frozen) {
    group.append(arrowLabel(endX - 16, arrow.endY + 17, "end", `${formatMoney(arrow.frozen)} frozen`, "var(--color-frozen)"));
  }
  return group;
}

/** Money that came back: down from the sender, along a lane, up into the receiver. */
function drawReturnArrow(arrow, laneY, offset) {
  const startX = arrow.from.x + MAP.nodeWidth - 24 - offset;
  const endX = arrow.to.x + 24 + offset;
  const endY = arrow.to.y + arrow.to.height;
  const color = arrowColor(arrow);
  const frozen = arrow.frozen ? `, ${formatMoney(arrow.frozen)} frozen` : "";

  const group = svg("g");
  group.append(
    svg("path", {
      d: `M ${startX} ${arrow.from.y + arrow.from.height} V ${laneY} H ${endX} V ${endY + 9}`,
      fill: "none", stroke: color, "stroke-width": 2, "stroke-dasharray": "6 4",
    }),
    svg("path", { d: `M ${endX} ${endY + 1} l -6 11 h 12 z`, fill: color }),
    arrowLabel(endX + 10, laneY - 6, "start", `${formatMoney(arrow.amount)} sent back${frozen}`)
  );
  return group;
}

/** Replaces the content of `container` with the map of `trail`. */
function drawMoneyMap(container, trail, ownBank) {
  const accounts = buildAccounts(trail);
  assignColumns(accounts);
  const { frames, width, height: mapHeight } = layOut(accounts);
  placeArrowEnds(accounts);

  const arrows = accounts.flatMap((account) => account.outgoing);
  const largestAmount = Math.max(...arrows.map((arrow) => arrow.amount), 1);

  const thickness = (arrow) => 1.5 + 3.5 * (arrow.amount / largestAmount);
  const returns = arrows.filter(isReturn);
  const height = mapHeight + returns.length * MAP.laneHeight;

  const picture = svg("svg", {
    width, height, viewBox: `0 0 ${width} ${height}`, role: "img",
    "aria-label": "Map of the stolen money. The same transfers are listed in the table below.",
  });
  picture.append(
    ...frames.map((frame) => drawFrame(frame, ownBank)),
    ...arrows.filter(isForward).map((arrow) => drawArrow(arrow, thickness(arrow))),
    ...returns.map((arrow, lane) => drawReturnArrow(arrow, mapHeight + (lane + 1) * MAP.laneHeight - 8, lane * 12)),
    ...accounts.map(drawAccount)
  );
  container.replaceChildren(picture);
}
