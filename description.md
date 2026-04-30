# Broker Trades Reconciliation Engine

## Context

You are part of the Operations team at a trading firm that executes a significant volume of OTC broker trades. In this world, things are… not always perfectly synchronized.

A typical trade looks like this:

- A trader and a broker agree on trade terms (often over the phone or chat)
- The trader books the trade in the internal system — sometimes immediately, sometimes after getting pulled into other discussions
- The broker prepares a written confirmation — but before clicking "Send", they might grab a coffee, take a walk, or get distracted by something else

Eventually, both sides record the trade. But "eventually" does not always mean "at the same time".

Because this process is manual, discrepancies can and do happen:

- Trades may be booked incorrectly
- Confirmations may contain mistakes
- Data may be missing or delayed

Operations is responsible for identifying these issues and ensuring that what was agreed is what was actually recorded. Your goal is to help bring control and clarity into this process.

---

## Data

You have access to two sources of data.

### Internal Trades

Trades booked in the internal system, stored in a single append-only dataset:

| Field         | Notes              |
|---------------|--------------------|
| `trade_id`    | Unique integer (M) |
| `inserted_at` |                    |
| `created_at`  |                    |
| `instrument`  |                    |
| `price`       |                    |
| `volume`      |                    |
| `fee`         |                    |
| `currency`    |                    |
| `trader`      |                    |
| `broker`      |                    |

### Broker Confirmations

Broker confirmations are stored in a separate append-only dataset:

| Field             | Notes              |
|-------------------|--------------------|
| `confirmation_id` | Unique integer (N) |
| `inserted_at`     |                    |
| `created_at`      |                    |
| `instrument`      |                    |
| `price`           |                    |
| `volume`          |                    |
| `fee`             |                    |
| `currency`        |                    |
| `trader`          |                    |
| `broker`          |                    |

> **Note:** Internal trades use identifier **M**, confirmations use identifier **N** — they are not the same. 🙂

In both datasets, rows are ordered by `inserted_at`, so you can assume new records appear over time. `created_at` represents when the trade happened and may not be ordered.

---

## Objective

Build a reconciliation tool that helps Operations understand:

- Which trades are **fully confirmed**
- Which trades are **not confirmed**
- What **needs attention**

### What does "matching" mean?

There is no shared identifier between internal trades and confirmations. A matching trade should agree on its **economic terms**:

- `instrument`
- `price`
- `volume`
- `fee`
- `currency`
- `trader`
- `broker`

> **Time** is a bit less precise — you can assume that trades that belong together happen on the **same day**.

---

## What Your Tool Should Do

For each internal trade:

**If a match is found and everything looks consistent:**
