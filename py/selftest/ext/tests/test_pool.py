from cpkg import api, pool


def test_pool_double():
    # api.double (and the compiled code it calls) runs only in the pool's worker process
    assert pool.run_in_pool(api.double, 3) == 6
