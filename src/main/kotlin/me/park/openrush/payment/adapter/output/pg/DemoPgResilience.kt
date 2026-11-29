package me.park.openrush.payment.adapter.output.pg

import io.github.resilience4j.bulkhead.BulkheadFullException
import io.github.resilience4j.bulkhead.BulkheadRegistry
import io.github.resilience4j.circuitbreaker.CallNotPermittedException
import io.github.resilience4j.circuitbreaker.CircuitBreaker
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry
import io.github.resilience4j.retry.RetryRegistry
import me.park.openrush.payment.application.exception.PaymentGatewayUnavailableException
import org.springframework.stereotype.Component
import java.util.function.Supplier

@Component
class DemoPgResilience(
    circuitBreakers: CircuitBreakerRegistry,
    bulkheads: BulkheadRegistry,
    retries: RetryRegistry,
) {
    private val confirmCircuit = circuitBreakers.circuitBreaker("demo-pg-confirm")
    private val lookupCircuit = circuitBreakers.circuitBreaker("demo-pg-lookup")
    private val cancelCircuit = circuitBreakers.circuitBreaker("demo-pg-cancel")
    private val bulkhead = bulkheads.bulkhead("demo-pg")
    private val lookupRetry = retries.retry("demo-pg-lookup")

    fun <T> confirm(call: () -> T): T = execute(confirmCircuit, call)

    fun <T> findByOrder(call: () -> T): T = lookupRetry.executeSupplier { execute(lookupCircuit, call) }

    fun <T> cancel(call: () -> T): T = execute(cancelCircuit, call)

    // 각 HTTP 시도마다 동시 호출 한도를 적용하고, 호출 한도 초과는 PG 장애율에서 제외한다.
    private fun <T> execute(circuitBreaker: CircuitBreaker, call: () -> T): T = try {
        circuitBreaker.executeSupplier { bulkhead.executeSupplier(Supplier(call)) }
    } catch (exception: CallNotPermittedException) {
        throw PaymentGatewayUnavailableException(exception)
    } catch (exception: BulkheadFullException) {
        throw PaymentGatewayUnavailableException(exception)
    }
}
