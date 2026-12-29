package com.goalstick.android.bluetooth

/** How one attempt at a request/response exchange with the stick ended. */
internal sealed class Attempt<out T> {
    data class Answered<T>(val value: T) : Attempt<T>()

    /**
     * The link was closed, either before the request could be written
     * ([sent] false) or before an answer came back ([sent] true).
     *
     * This is routine, not an error: the stick serves one phone at a time and
     * hangs up on one that has been silent for a minute, and it drops the
     * connection when it enters or leaves pairing mode. The phone only finds
     * out at its next request.
     */
    data class LinkLost(val sent: Boolean) : Attempt<Nothing>()

    /** The stick did not answer in time. It may still be working on the request. */
    object TimedOut : Attempt<Nothing>()
}

/**
 * Run [attempt]; if the link turns out to be closed, [reconnect] and run it
 * once more.
 *
 * A request that timed out is never sent again. One that was written before
 * the link dropped is sent again only if [resendAfterSent] says a second
 * copy would be harmless.
 */
internal suspend fun <T> exchangeWithReconnect(
    resendAfterSent: Boolean,
    attempt: suspend () -> Attempt<T>,
    reconnect: suspend () -> Boolean
): Attempt<T> {
    val first = attempt()
    if (first !is Attempt.LinkLost) return first
    if (first.sent && !resendAfterSent) return first
    if (!reconnect()) return first
    return attempt()
}
