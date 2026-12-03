# How we cut checkout failures by a third

In October our checkout error rate hit 4.1% of attempts, roughly 900 failed orders a week. Most failures clustered around two causes: card declines we retried too aggressively, and a race between inventory holds and payment capture.

We instrumented every step with timings first. The middle value for the whole flow was 2.8 seconds; the payment gateway alone took 1.9 seconds of that. Anything past two seconds tracked closely with abandonment in our logs.

## What we changed

First, we stopped retrying soft declines more than once and showed the bank message word for word instead of our generic error. Second, we moved the inventory hold to after authorization rather than before it. The second change was the one I got wrong at first: holding after auth briefly oversold two items during a sale, and we had to cancel eleven orders by hand.

Priya Nair ran the rollout on 14 November. Arjun Mehta reviewed the gateway logs line by line. The on-call engineer watched the dashboard through the first weekend.

## Results after four weeks

The failure rate sits at 2.7%. Median checkout time is down to 1.6 seconds. International cards still fail twice as often, and that is the next thing we plan to dig into. The full method is written up on our engineering blog for anyone facing the same race.
