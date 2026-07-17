from crawler import Crawler

def on_result(res):
    print("RES:", len(res))

def on_prog(prog):
    print("PROG:", prog)

def on_fin(stats):
    print("FIN:", stats)

settings = {
    "crawlMode": "spider",
    "includeRules": [],
    "excludeRules": [],
    "maxUrls": 10
}
crawler = Crawler(["https://shafa.ua/"], settings, on_result, on_prog, on_fin)
crawler.start()
crawler.thread.join()
