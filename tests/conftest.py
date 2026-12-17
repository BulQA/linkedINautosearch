def pytest_addoption(parser):
    parser.addoption(
        "--real-chrome",
        action="store_true",
        help="Запустить интеграционные тесты в отдельных окнах Google Chrome.",
    )
