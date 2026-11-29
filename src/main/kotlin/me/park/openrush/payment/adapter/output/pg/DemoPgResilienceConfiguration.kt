package me.park.openrush.payment.adapter.output.pg

import feign.FeignException
import feign.RetryableException
import io.github.resilience4j.bulkhead.BulkheadConfig
import io.github.resilience4j.bulkhead.BulkheadRegistry
import io.github.resilience4j.circuitbreaker.CircuitBreakerConfig
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry
import io.github.resilience4j.micrometer.tagged.TaggedBulkheadMetrics
import io.github.resilience4j.micrometer.tagged.TaggedCircuitBreakerMetrics
import io.github.resilience4j.micrometer.tagged.TaggedRetryMetrics
import io.github.resilience4j.retry.RetryConfig
import io.github.resilience4j.retry.RetryRegistry
import me.park.openrush.payment.application.exception.PaymentGatewayUnavailableException
import org.apache.hc.core5.http.ConnectionRequestTimeoutException
import org.springframework.beans.factory.annotation.Value
import org.springframework.context.annotation.Bean
import org.springframework.context.annotation.Configuration
import java.io.IOException
import java.time.Duration

@Configuration(proxyBeanMethods = false)
class DemoPgResilienceConfiguration {
    @Bean
    fun demoPgCircuitBreakers(
        @Value("\${payment.demo-pg.resilience.open-duration}") openDuration: Duration,
        @Value("\${payment.demo-pg.resilience.slow-call-duration}") slowCallDuration: Duration,
    ): CircuitBreakerRegistry = CircuitBreakerRegistry.of(
        CircuitBreakerConfig.custom()
            .slidingWindowSize(20)
            .minimumNumberOfCalls(10)
            .failureRateThreshold(50f)
            .slowCallRateThreshold(50f)
            .slowCallDurationThreshold(slowCallDuration)
            .waitDurationInOpenState(openDuration)
            .permittedNumberOfCallsInHalfOpenState(2)
            .ignoreException { it !is PaymentGatewayUnavailableException }
            .build(),
    )

    @Bean
    fun demoPgBulkheads(
        @Value("\${spring.cloud.openfeign.httpclient.max-connections}") maxConnections: Int,
        @Value("\${spring.cloud.openfeign.httpclient.max-connections-per-route}") maxConnectionsPerRoute: Int,
    ): BulkheadRegistry = BulkheadRegistry.of(
        BulkheadConfig.custom()
            .maxConcurrentCalls(minOf(maxConnections, maxConnectionsPerRoute))
            .maxWaitDuration(Duration.ZERO)
            .build(),
    )

    @Bean
    fun demoPgRetries(): RetryRegistry = RetryRegistry.of(
        RetryConfig.custom<Any>()
            .maxAttempts(2)
            .waitDuration(Duration.ZERO)
            .retryOnException { exception ->
                val cause = (exception as? PaymentGatewayUnavailableException)?.cause as? FeignException
                    ?: return@retryOnException false
                val transportError = cause.cause
                cause.status() in 500..599 || cause.status() == 408 ||
                    (cause is RetryableException && transportError is IOException && transportError !is ConnectionRequestTimeoutException)
            }
            .build(),
    )

    @Bean
    fun demoPgCircuitBreakerMetrics(registry: CircuitBreakerRegistry) =
        TaggedCircuitBreakerMetrics.ofCircuitBreakerRegistry(registry)

    @Bean
    fun demoPgBulkheadMetrics(registry: BulkheadRegistry) = TaggedBulkheadMetrics.ofBulkheadRegistry(registry)

    @Bean
    fun demoPgRetryMetrics(registry: RetryRegistry) = TaggedRetryMetrics.ofRetryRegistry(registry)
}
