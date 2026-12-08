from concurrent.futures import ProcessPoolExecutor


def run_in_pool(fn, *args):
    with ProcessPoolExecutor(1) as ex:
        return ex.submit(fn, *args).result()
