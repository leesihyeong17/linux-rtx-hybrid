// SPDX-License-Identifier: GPL-2.0
/* Included after b_benchmark.c in a disposable comparison kernel. */
#define APPEND_QUEUES 256
#define APPEND_PER_QUEUE 16

struct append_queue {
	struct socket *sock;
	struct sk_buff *pending[APPEND_PER_QUEUE];
};

static int __init append_prepare(struct append_queue *q, unsigned int n)
{
	struct sk_buff *skb;
	struct sock *sk;
	unsigned int i;
	int err;

	/*
	 * Private unbound sockets never enter the TCP lookup tables.
	 * The initcall exclusively owns all queues through teardown.
	 */
	err = sock_create_kern(&init_net, AF_INET, SOCK_STREAM, IPPROTO_TCP,
			       &q->sock);
	if (err)
		return err;
	sk = q->sock->sk;
	sk->sk_sndbuf = 1024 * 1024;
	for (i = 0; i < n; i++) {
		skb = bm_skb(sk, 1000 + i * BM_BYTES, BM_BYTES);
		if (!skb)
			return -ENOMEM;
		rtx_append(sk, skb);
		bm_account_link(sk, skb);
	}
	if (bm_valid(sk) != n)
		return -EINVAL;
	for (i = 0; i < APPEND_PER_QUEUE; i++) {
		skb = bm_skb(sk, 1000 + (n + i) * BM_BYTES, BM_BYTES);
		if (!skb)
			return -ENOMEM;
		q->pending[i] = skb;
	}
	return 0;
}

#ifdef CONFIG_TCP_RTX_STATS
static u64 __init append_promotions(void)
{
	u64 sum = 0;
	int cpu;

	for_each_possible_cpu(cpu)
		sum += per_cpu(rtx_stats, cpu).cnt[RTX_STAT_PROMOTE];
	return sum;
}
#endif

static int __init append_window(unsigned int n, unsigned int round)
{
	struct append_queue *queues, *q;
	unsigned int i, j;
	u64 start, ns = 0;
	bool linked = false;
	int err = 0;
	s64 promotions = -1;

	queues = kvcalloc(APPEND_QUEUES, sizeof(*queues), GFP_KERNEL);
	if (!queues)
		return -ENOMEM;
	for (i = 0; i < APPEND_QUEUES; i++) {
		err = append_prepare(&queues[i], n);
		if (err)
			goto out;
	}

#ifdef CONFIG_TCP_RTX_STATS
	promotions = append_promotions();
#endif
	start = ktime_get_ns();
	for (i = 0; i < APPEND_QUEUES; i++) {
		q = &queues[i];
		for (j = 0; j < APPEND_PER_QUEUE; j++)
			rtx_append(q->sock->sk, q->pending[j]);
	}
	ns = ktime_get_ns() - start;
	linked = true;
#ifdef CONFIG_TCP_RTX_STATS
	promotions = append_promotions() - promotions;
	if (promotions != (IS_ENABLED(CONFIG_TCP_RTX_HYBRID) && n == 64 ?
			   APPEND_QUEUES * APPEND_PER_QUEUE : 0))
		err = -EINVAL;
#endif
out:
	for (i = 0; i < APPEND_QUEUES; i++) {
		struct sock *sk;

		q = &queues[i];
		if (!q->sock)
			continue;
		sk = q->sock->sk;
		for (j = 0; j < APPEND_PER_QUEUE && q->pending[j]; j++) {
			if (linked)
				bm_account_link(sk, q->pending[j]);
			else
				sk_wmem_free_skb(sk, q->pending[j]);
		}
		if (linked && bm_valid(sk) != n + APPEND_PER_QUEUE)
			err = -EINVAL;
		tcp_write_queue_purge(sk);
		sock_release(q->sock);
		cond_resched();
	}
	kvfree(queues);
	pr_info("RTXSAT round=%u start=%u ops=%u ns=%llu promote=%lld err=%d\n",
		round, n, linked ? APPEND_QUEUES * APPEND_PER_QUEUE : 0,
		ns, promotions, err);
	return err;
}

static int __init append_windows_init(void)
{
	static const unsigned int starts[] = {
		0, 64,
#ifndef CONFIG_TCP_RTX_HYBRID
		48,
#endif
	};
	unsigned int i, round;
	int err;

	if (!bm_iterations || bm_iterations > 10000)
		return -EINVAL;
	for (round = 0; round <= bm_iterations; round++) {
		for (i = 0; i < ARRAY_SIZE(starts); i++) {
			unsigned int index = i < 2 ? i ^ (round & 1) : i;

			err = append_window(starts[index], round);
			if (err)
				return err;
		}
	}
	return 0;
}
late_initcall(append_windows_init);
