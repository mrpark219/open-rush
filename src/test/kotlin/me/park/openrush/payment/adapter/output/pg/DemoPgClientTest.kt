package me.park.openrush.payment.adapter.output.pg

import feign.FeignException
import io.github.resilience4j.bulkhead.BulkheadFullException
import io.github.resilience4j.circuitbreaker.CallNotPermittedException
import io.github.resilience4j.circuitbreaker.CircuitBreaker
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry
import me.park.openrush.payment.application.exception.PaymentGatewayRejectedException
import me.park.openrush.payment.application.exception.PaymentGatewayUnavailableException
import me.park.openrush.payment.application.provided.PaymentApprovalCommand
import me.park.openrush.payment.application.provided.PaymentCancellationCommand
import me.park.openrush.support.pg.DemoPgStubServer
import me.park.openrush.support.pg.reply
import me.park.openrush.config.FeignConfiguration
import org.apache.hc.core5.http.ConnectionRequestTimeoutException
import org.junit.jupiter.api.AfterAll
import org.junit.jupiter.api.BeforeEach
import org.junit.jupiter.api.Test
import org.springframework.beans.factory.annotation.Autowired
import org.springframework.boot.autoconfigure.EnableAutoConfiguration
import org.springframework.boot.jdbc.autoconfigure.DataSourceAutoConfiguration
import org.springframework.boot.test.context.SpringBootTest
import org.springframework.context.annotation.Configuration
import org.springframework.context.annotation.Import
import org.springframework.test.context.DynamicPropertyRegistry
import org.springframework.test.context.DynamicPropertySource
import tools.jackson.databind.ObjectMapper
import java.net.SocketTimeoutException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertIs
import kotlin.test.assertNull
import kotlin.test.assertTrue

@SpringBootTest(
    classes = [DemoPgClientTest.TestApplication::class],
    properties = [
        "spring.cloud.openfeign.httpclient.max-connections=1",
        "spring.cloud.openfeign.httpclient.max-connections-per-route=1",
        "payment.demo-pg.resilience.open-duration=1s",
    ],
)
class DemoPgClientTest {
    @Autowired
    private lateinit var demoPgClient: DemoPgClient

    @Autowired
    private lateinit var paymentGateway: DemoPaymentGatewayAdapter

    @Autowired
    private lateinit var circuitBreakers: CircuitBreakerRegistry

    @Autowired
    private lateinit var objectMapper: ObjectMapper

    @BeforeEach
    fun setUp() {
        circuitBreakers.allCircuitBreakers.forEach { it.reset() }
        demoPgStubServer.requests.clear()
        demoPgStubServer.respond = { error("테스트에서 PG 응답을 설정해야 합니다.") }
    }

    @Test
    fun `503으로 열린 승인 서킷은 승인만 차단하고 두 번의 정상 응답으로 닫힌다`() {
        demoPgStubServer.respond = { exchange ->
            when (exchange.requestURI.path) {
                "/v1/payments/confirm" -> exchange.reply(503, "{}")
                "/v1/payments/PK-1001/cancel" -> exchange.reply(200, CANCELED_RESPONSE)
                else -> exchange.reply(404, "{}")
            }
        }
        val confirmCircuit = circuitBreakers.circuitBreaker("demo-pg-confirm")
        repeat(10) {
            val failure = assertFailsWith<PaymentGatewayUnavailableException> { paymentGateway.confirm(approvalCommand) }
            assertEquals(503, assertIs<FeignException>(failure.cause).status())
        }
        assertEquals(CircuitBreaker.State.OPEN, confirmCircuit.state)
        val blocked = assertFailsWith<PaymentGatewayUnavailableException> { paymentGateway.confirm(approvalCommand) }
        assertIs<CallNotPermittedException>(blocked.cause)
        assertEquals(10, demoPgStubServer.requests.size)
        assertNull(paymentGateway.findByOrder(approvalCommand))
        assertEquals("CANCEL-1", paymentGateway.cancel(cancellationCommand).cancellationId)

        demoPgStubServer.respond = { it.reply(200, DONE_RESPONSE) }
        Thread.sleep(1100)
        assertEquals(approvalCommand.paymentKey, paymentGateway.confirm(approvalCommand).paymentKey)
        assertEquals(CircuitBreaker.State.HALF_OPEN, confirmCircuit.state)
        assertEquals(approvalCommand.paymentKey, paymentGateway.confirm(approvalCommand).paymentKey)
        assertEquals(CircuitBreaker.State.CLOSED, confirmCircuit.state)
        assertEquals(14, demoPgStubServer.requests.size)
    }

    @Test
    fun `조회 503만 즉시 한 번 더 시도하고 404와 카드 거절은 장애율에 넣지 않는다`() {
        val lookupCount = AtomicInteger()
        demoPgStubServer.respond = { exchange ->
            if (exchange.requestMethod == "GET") {
                exchange.reply(if (lookupCount.getAndIncrement() == 0) 503 else 404, "{}")
            } else {
                exchange.reply(403, """{"code":"REJECT_CARD_PAYMENT"}""")
            }
        }
        assertNull(paymentGateway.findByOrder(approvalCommand))
        val lookupMetrics = circuitBreakers.circuitBreaker("demo-pg-lookup").metrics
        assertEquals(1, lookupMetrics.numberOfFailedCalls)
        assertEquals(1, lookupMetrics.numberOfSuccessfulCalls)

        repeat(10) {
            assertFailsWith<PaymentGatewayRejectedException> { paymentGateway.confirm(approvalCommand) }
        }
        val confirmCircuit = circuitBreakers.circuitBreaker("demo-pg-confirm")
        assertEquals(CircuitBreaker.State.CLOSED, confirmCircuit.state)
        assertEquals(0, confirmCircuit.metrics.numberOfBufferedCalls)
        assertEquals(List(2) { "GET" } + List(10) { "POST" }, demoPgStubServer.requests.map { it.method })
    }

    @Test
    fun `식별자가 다른 조회 응답은 장애로 기록하고 재시도하지 않는다`() {
        demoPgStubServer.respond = { it.reply(200, DONE_RESPONSE.replace("PK-1001", "WRONG-KEY")) }
        assertFailsWith<PaymentGatewayUnavailableException> { paymentGateway.findByOrder(approvalCommand) }
        assertEquals("GET", demoPgStubServer.requests.single().method)
        assertEquals(1, circuitBreakers.circuitBreaker("demo-pg-lookup").metrics.numberOfFailedCalls)
    }

    @Test
    fun `지연된 승인 호출이 벌크헤드를 점유하면 조회와 취소는 PG까지 전달되지 않는다`() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val caller = Executors.newSingleThreadExecutor()
        demoPgStubServer.respond = {
            entered.countDown()
            release.await(5, TimeUnit.SECONDS)
            it.close()
        }
        try {
            val approval = caller.submit<PaymentGatewayUnavailableException> {
                assertFailsWith { paymentGateway.confirm(approvalCommand) }
            }
            assertTrue(entered.await(5, TimeUnit.SECONDS))

            val lookup = assertFailsWith<PaymentGatewayUnavailableException> { paymentGateway.findByOrder(approvalCommand) }
            val cancel = assertFailsWith<PaymentGatewayUnavailableException> { paymentGateway.cancel(cancellationCommand) }
            assertIs<BulkheadFullException>(lookup.cause)
            assertIs<BulkheadFullException>(cancel.cause)
            assertEquals(0, circuitBreakers.circuitBreaker("demo-pg-lookup").metrics.numberOfBufferedCalls)
            assertEquals(0, circuitBreakers.circuitBreaker("demo-pg-cancel").metrics.numberOfBufferedCalls)
            assertIs<SocketTimeoutException>(approval.get(5, TimeUnit.SECONDS).cause?.cause)
            assertEquals(listOf("POST"), demoPgStubServer.requests.map { it.method })
            demoPgStubServer.respond = { it.reply(404, "{}") }
            assertNull(paymentGateway.findByOrder(approvalCommand))
            assertEquals(listOf("POST", "GET"), demoPgStubServer.requests.map { it.method })
        } finally {
            release.countDown()
            caller.shutdownNow()
        }
    }

    @Test
    fun `취소 요청은 결제 키와 멱등 키 및 취소 금액을 전달한다`() {
        demoPgStubServer.respond = {
            it.reply(
                200,
                """{"paymentKey":"PK-1001","orderId":"ORDER-1001","currency":"KRW","totalAmount":15000,"balanceAmount":0,"status":"CANCELED","cancels":[{"transactionKey":"CANCEL-1","cancelAmount":15000,"cancelReason":"예약 확정 실패","cancelStatus":"DONE"}]}"""
            )
        }
        val response = demoPgClient.cancel("PK-1001", "cancel-order-1001", DemoPgCancelRequest("예약 확정 실패", 15000))
        val request = demoPgStubServer.requests.single()
        assertEquals("POST", request.method)
        assertEquals("/v1/payments/PK-1001/cancel", request.path)
        assertEquals("cancel-order-1001", request.idempotencyKey)
        assertEquals(15000L, objectMapper.readTree(request.body)["cancelAmount"].asLong())
        assertEquals("예약 확정 실패", objectMapper.readTree(request.body)["cancelReason"].asString())
        assertEquals("CANCEL-1", response.cancels.single().transactionKey)
    }

    @Test
    fun `승인과 주문 조회가 요청 규약을 지키고 같은 커넥션을 재사용한다`() {
        demoPgStubServer.respond = { exchange -> exchange.reply(200, DONE_RESPONSE) }

        val approved = demoPgClient.confirm("confirm-order-1001", approvalRequest)
        val found = demoPgClient.findByOrder("ORDER-1001")

        assertEquals(DemoPgPaymentResponse("PK-1001", "ORDER-1001", "KRW", 15000, 15000, "DONE"), approved)
        assertEquals(approved, found)
        val (post, get) = demoPgStubServer.requests
        assertEquals("POST", post.method)
        assertEquals("/v1/payments/confirm", post.path)
        assertEquals("confirm-order-1001", post.idempotencyKey)
        val body = objectMapper.readTree(post.body)
        assertEquals("PK-1001", body["paymentKey"].asString())
        assertEquals("ORDER-1001", body["orderId"].asString())
        assertEquals(15000L, body["amount"].asLong())
        assertEquals("GET", get.method)
        assertEquals("/v1/payments/orders/ORDER-1001", get.path)
        assertEquals(post.remotePort, get.remotePort)
        assertEquals(2, demoPgStubServer.requests.size)
    }

    @Test
    fun `주문 미존재와 카드 거절을 HTTP 상태와 PG 오류 코드로 구분한다`() {
        demoPgStubServer.respond = { exchange ->
            if (exchange.requestMethod == "GET") exchange.reply(404, """{"code":"NOT_FOUND_PAYMENT"}""")
            else exchange.reply(403, """{"code":"REJECT_CARD_PAYMENT"}""")
        }

        val missing = assertFailsWith<FeignException.NotFound> { demoPgClient.findByOrder("ORDER-MISSING") }
        val rejected =
            assertFailsWith<FeignException.Forbidden> { demoPgClient.confirm("confirm-order-1001", approvalRequest) }
        assertEquals("NOT_FOUND_PAYMENT", objectMapper.readTree(missing.contentUTF8())["code"].asString())
        assertEquals("REJECT_CARD_PAYMENT", objectMapper.readTree(rejected.contentUTF8())["code"].asString())
        assertEquals(2, demoPgStubServer.requests.size)
    }

    @Test
    fun `PG가 Retry-After와 503을 반환해도 승인은 한 번만 호출한다`() {
        demoPgStubServer.respond = { exchange ->
            exchange.responseHeaders.set("Retry-After", "0")
            exchange.reply(503, """{"code":"PROVIDER_ERROR"}""")
        }

        val failure = assertFailsWith<FeignException> { demoPgClient.confirm("confirm-order-1001", approvalRequest) }
        assertEquals(503, failure.status())
        assertEquals("PROVIDER_ERROR", objectMapper.readTree(failure.contentUTF8())["code"].asString())
        assertEquals(1, demoPgStubServer.requests.size)
    }

    @Test
    fun `승인이 커넥션을 점유하면 조회에는 풀 대기 제한을 적용하고 승인에는 읽기 제한을 적용한다`() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val caller = Executors.newSingleThreadExecutor()
        demoPgStubServer.respond = { exchange ->
            entered.countDown()
            release.await(5, TimeUnit.SECONDS)
            exchange.reply(200, DONE_RESPONSE)
        }
        try {
            val approval = caller.submit<FeignException> {
                assertFailsWith { demoPgClient.confirm("confirm-order-1001", approvalRequest) }
            }
            assertTrue(entered.await(5, TimeUnit.SECONDS))

            val lookup = assertFailsWith<FeignException> { demoPgClient.findByOrder("ORDER-1001") }
            assertTrue(lookup.cause is ConnectionRequestTimeoutException, lookup.toString())
            val expired = approval.get(5, TimeUnit.SECONDS)
            assertTrue(expired.cause is SocketTimeoutException, expired.toString())
            assertEquals(listOf("POST"), demoPgStubServer.requests.map { it.method })
        } finally {
            release.countDown()
            caller.shutdownNow()
        }
    }

    @Configuration(proxyBeanMethods = false)
    @EnableAutoConfiguration(exclude = [DataSourceAutoConfiguration::class])
    @Import(FeignConfiguration::class, DemoPgResilienceConfiguration::class, DemoPgResilience::class, DemoPaymentGatewayAdapter::class)
    class TestApplication

    companion object {
        private const val DONE_RESPONSE =
            """{"paymentKey":"PK-1001","orderId":"ORDER-1001","currency":"KRW","totalAmount":15000,"balanceAmount":15000,"status":"DONE","version":"2022-11-16"}"""
        private const val CANCELED_RESPONSE =
            """{"paymentKey":"PK-1001","orderId":"ORDER-1001","currency":"KRW","totalAmount":15000,"balanceAmount":0,"status":"CANCELED","cancels":[{"transactionKey":"CANCEL-1","cancelAmount":15000,"cancelReason":"예약 확정 실패","cancelStatus":"DONE"}]}"""
        private val approvalRequest = DemoPgConfirmRequest("PK-1001", "ORDER-1001", 15000)
        private val approvalCommand = PaymentApprovalCommand(
            provider = "demo-pg",
            paymentKey = "PK-1001",
            orderNumber = "ORDER-1001",
            amount = 15000,
            idempotencyKey = "confirm-order-1001",
        )
        private val cancellationCommand = PaymentCancellationCommand(
            provider = "demo-pg",
            paymentKey = "PK-1001",
            orderNumber = "ORDER-1001",
            amount = 15000,
            currency = "KRW",
            reason = "예약 확정 실패",
            idempotencyKey = "cancel-order-1001",
            totalAmount = 15000,
            expectedBalanceAmount = 0,
        )
        private val demoPgStubServer = DemoPgStubServer()

        @JvmStatic
        @DynamicPropertySource
        fun mockPgAddress(registry: DynamicPropertyRegistry) {
            registry.add("payment.demo-pg.base-url") { demoPgStubServer.baseUrl }
        }

        @JvmStatic
        @AfterAll
        fun stopServer() {
            demoPgStubServer.close()
        }
    }
}
