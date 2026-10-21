import { useEffect, useState } from 'react'

/** One request's outcome as a screen draws it: nothing yet, the answer, or the refusal. */
export interface Answer<T> {
    value: T | null
    refusal: string | null
}

/**
 * Ask once per `key`, and drop an answer that lands after the screen moved on.
 *
 * The key, not the loader, is what decides when to ask again: loaders are written inline, and a
 * new closure every render must not be a new request every render.
 */
export function useAnswer<T>(key: string | null, load: () => Promise<T>): Answer<T> {
    const [answer, setAnswer] = useState<Answer<T> & { key: string | null }>({
        key: null,
        value: null,
        refusal: null,
    })

    useEffect(() => {
        if (key === null) return
        let live = true
        load().then(
            (value) => {
                if (live) setAnswer({ key, value, refusal: null })
            },
            (error: Error) => {
                if (live) setAnswer({ key, value: null, refusal: error.message })
            },
        )
        return () => {
            live = false
        }
        // oxlint-disable-next-line react/exhaustive-deps -- the key is the request; see above.
    }, [key])

    // An answer to the previous key is not this key's answer.
    return answer.key === key ? answer : { value: null, refusal: null }
}
