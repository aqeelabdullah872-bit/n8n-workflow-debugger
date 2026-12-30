# Common n8n failures

General patterns, not records of real incidents. A match here makes a cause **Likely**. It becomes
**Confirmed** only when the execution data directly shows it.

"Topic" is the parser's `checks` topic. The parser flags settings that could cause trouble, so a flag alone
proves nothing, and a cause can be present without a flag.

| Symptom | Start with |
|---|---|
| Empty, `undefined` or `null` value | 1, then 2 |
| Only the first item processed, or too few items | 2, 3, 4 |
| Duplicate messages, rows or orders | 4, 5, 6, 3 |
| Caller times out, or gets an empty or early reply | 6 |
| 401 or 403 | 7 |
| Run shows success but the result is wrong or missing | Silent failures, then 1 |

## 1. Incorrect expression path
**Topic:** `expression path`
- **Symptom:** a value is empty or `undefined`, or an error says a referenced node was not executed.
- **Check:** compare the path with the item the node actually received. Look for:
  - a changed level (webhook data usually sits under `$json.body`, not `$json`)
  - different capitals or spaces in a field name
  - a renamed node, or one on a branch that did not run
  - `$json` used after a node that replaced the data (it only means the previous node's output)
- **Smallest fix:** correct the path. To reach an earlier node, use `$('Node name').item.json.field`.
- **Test:** the failing input. Expect the field to be filled.

## 2. Item versus array
**Topic:** none. Compare `items_per_output` and `fields` between the good and failed runs.
- **Symptom:** only the first record is handled, or a whole list lands in one field.
- **Check:** is it one item holding a list (`{"rows": [..]}`), or many items? A type change such as `dict` to
  `list` between runs is direct evidence. Also look for `.first()`, `[0]`, or a Code node returning one object.
- **Smallest fix:** Split Out to turn a list into items, or Aggregate to turn items into one list.
- **Test:** inputs with zero, one and three records. Expect the same number of results.

## 3. Merge mode
**Topic:** `merge mode`
- **Symptom:** missing, unpaired or multiplied rows after a Merge node.
- **Check:** compare the item counts entering and leaving it.
  - Append: the sum of the inputs.
  - Combine by position: pairs by order, and drops unpaired items unless told to keep them.
  - Combine by matching fields: needs equal values of the same type. Repeated keys multiply rows.
  - All possible combinations: input 1 count × input 2 count.
- **Smallest fix:** change the mode or the matching field.
- **Test:** two small inputs with one matching and one unmatched record. State the exact expected rows.

## 4. Missing "Execute Once"
**Topic:** none, or `repeated runs` when several connections enter one node
- **Symptom:** an action happens once per item when it should happen once per run.
- **Check:** does the node's output count equal its input count when one was expected? For `repeated runs`, does
  `runs` show more than one?
- **Smallest fix:** turn on Execute Once in the node's settings (`"executeOnce": true`). It uses only the first
  item, so if the action needs all of them, use Aggregate first. If separate branches cause the repeat, join
  them with a Merge node.
- **Test:** three input items. Expect one action.

## 5. Retries causing duplicates
**Topic:** `retries`
- **Symptom:** the same message, row or payment appears two or more times, often after a timeout.
- **Check:** is Retry On Fail on for a node that creates or sends something? Is there a `retry_of` execution? Does
  the sender retry its webhook when it gets no quick reply (see 6)? Equal `#` numbers in redacted output mean
  equal values. The node's data may show only its final try, so also check the receiving service's log.
- **Smallest fix:** check for an existing record before creating one, or send the service's idempotency key.
  Turning retries off stops the duplicates but loses the recovery, so say so.
- **Test:** the same input twice. Expect one record.

## 6. Webhook response timing
**Topic:** `webhook response`
- **Symptom:** the caller times out, retries, or gets a reply before the result exists.
- **Check** the Webhook node's response mode:
  - `onReceived`: replies at once, so the reply cannot contain results.
  - `lastNode`: replies when the workflow ends, so slow workflows time out.
  - `responseNode`: every path, including error paths, must reach a Respond to Webhook node.
- **Smallest fix:** reply at once if the caller only needs a receipt. Otherwise put Respond to Webhook before
  the slow steps, on every path.
- **Test:** one request per branch. State the expected status, body and longest acceptable wait.

## 7. Credentials
**Topic:** none. The parser lists credential types only, never names or values.
- **Symptom:** 401 (not recognised) or 403 (recognised but not allowed), or it works in one workflow only.
- **Check:** expired token, missing permission, wrong account, test credential used in production, or a
  credential not reselected after import. A 403 can also be a quota or access rule, so read the message.
- **Smallest fix:** the user reconnects or reselects the credential in n8n. Never ask for the secret.
- **Test:** run only that node with a harmless read. Expect a 2xx response.

## Silent failures
**Topic:** `silent failure`
Not a cause but a reason the cause is hidden. "Continue" on error lets a run finish as success, and an
unconnected error output drops items. Look for `items_carrying_errors` above zero, then diagnose the original
error. Connecting the error output makes it visible but does not fix it.
